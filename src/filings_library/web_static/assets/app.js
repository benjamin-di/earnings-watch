// Filings Library — Read-Only Institutional Research Workspace (zero external runtime deps).

const FAMILY_LABELS = {
  "annual_report": "Annual",
  "quarterly_report": "Quarterly",
  "interim_report": "Interim",
  "results_release": "Results",
  "financial_statements": "Financials",
  "current_report": "Current",
  "proxy": "Proxy",
  "transcript": "Transcript",
  "presentation": "Presentation",
  "databook": "Databook",
  "webcast": "Webcast",
  "offering": "Offering",
  "circular": "Circular",
  "other": "Other",
};

const FAMILY_ORDER = Object.keys(FAMILY_LABELS);
const COMPARABLE_FAMILIES = new Set(["annual_report", "quarterly_report", "interim_report"]);

const ADAPTER_LABELS = {
  earnings_watch: "Issuer IR",
  sec_edgar: "SEC",
  hkexnews: "HKEX",
  asx: "ASX",
  esef_xbrl: "ESEF",
};

export function formatAdapterLabel(adapter) {
  const raw = String(adapter || "").trim();
  if (!raw) return "";
  return ADAPTER_LABELS[raw.toLowerCase()] || raw;
}

export function formatAdaptersSummary(adapters) {
  if (!Array.isArray(adapters) || !adapters.length) return "none";
  const seen = new Set();
  const labels = [];
  for (const raw of adapters) {
    const lbl = formatAdapterLabel(raw);
    if (lbl && !seen.has(lbl)) {
      seen.add(lbl);
      labels.push(lbl);
    }
  }
  return labels.length ? labels.join(", ") : "none";
}

export function normalizeCompanyTab(rawTab) {
  const key = String(rawTab || "").trim().toLowerCase();
  if (key === "calendar" || key === "events") return "events";
  if (key === "filings" || key === "financials" || key === "news") return key;
  return "filings";
}

export function hasCompanyFinancials(company) {
  return Boolean(company?.has_company_facts || company?.has_as_reported);
}

export function renderCompanyFinancialsBadgeHtml(company) {
  if (!hasCompanyFinancials(company)) return "";
  if (company?.financials_source === "xbrl" || (company?.has_company_facts && !company?.financials_source)) {
    return '<span class="badge badge-green">XBRL</span>';
  }
  return '<span class="badge badge-muted">FIN</span>';
}

export function defaultCompanyTab(company, explicitTab = "") {
  const raw = String(explicitTab || "").trim();
  const hasDocs = Number(company?.document_count || 0) > 0;
  if (raw) {
    const normalized = normalizeCompanyTab(raw);
    if (normalized === "financials" && !hasCompanyFinancials(company)) {
      return hasDocs ? "filings" : "events";
    }
    return normalized;
  }
  return hasDocs ? "filings" : "events";
}

export function formatCompanyCoverage(companies) {
  const list = Array.isArray(companies) ? companies : [];
  const total = list.length;
  const covered = list.filter((c) => Number(c?.document_count || 0) > 0).length;
  return { covered, total, label: `${covered}/${total} indexed` };
}

const state = {
  me: null,
  companies: [],
  peers: [], // kept for comparison; nobody follows them
  view: "companies", // "companies" | "reader" | "xbrl"
  selectedCompany: null,
  unknownCompany: null,
  companyTab: "filings", // "filings" | "financials" | "events" | "news"
  railScope: "all", // "all" | "holdings" | "watchlist" | "peers"
  mobileShowList: false,
  companyCalendar: null,
  companyNews: null,
  companyMarket: null,
  companyCapitalReturns: null,
  marketRange: "1y",
  marketChartOpen: false,
  marketChartLoading: false,
  activeArticle: null,
  articleLoading: false,
  familyFilter: "",
  companyDocs: [],
  companyDocsSourceKey: null,
  companyDocsError: null,
  companyDocsLoading: false,
  latestDocs: [],
  latestLoading: false,
  bankCompsActive: false,
  bankComps: null,
  bankCompsLoading: false,
  bankCompsError: null,
  bankCompsSort: { key: "p_to_tbv", dir: "asc" },
  bankCompsSeq: 0,
  bankCompsScope: "all", // "all" | "followed"
  // Reader state
  docId: null,
  docDetail: null,
  activeLocator: "",
  activeQuery: "",
  sectionData: null,
  readerMode: "structured", // "structured" | "raw"
  drawerOpen: false,
  drawerTab: "redline", // "redline" | "xbrl"
  diffTargetId: null,
  diffChangesOnly: true,
  diffData: null,
  diffLoading: false,
  companyFacts: null,
  companyFactsSourceKey: null,
  companyFactsPeriodicity: "annual",
  companyFactsLoading: false,
  companyFinSubtab: "pnl", // "pnl" | "bs" | "cf" | "ratios" | "standardized"
  companyFinOrder: (() => {
    try {
      const saved = typeof localStorage !== "undefined" ? localStorage.getItem("earnings_watch_fin_order") : null;
      return saved === "desc" ? "desc" : "asc";
    } catch {
      return "asc";
    }
  })(), // "asc" (Old->New) | "desc" (New->Old)
  companyFinRange: (() => {
    try {
      const saved = typeof localStorage !== "undefined" ? localStorage.getItem("earnings_watch_fin_range") : null;
      return saved === "2y" || saved === "all" ? saved : "4y";
    } catch {
      return "4y";
    }
  })(), // "2y" (8Q) | "4y" (16Q) | "all"
  companyFinInlineYoy: false,
  companyFinChartKeys: [],
  companyAsReported: null,
  companyAsReportedSourceKey: null,
  companyAsReportedError: null,
  companyAsReportedLoading: false,
  companyAsReportedPeriodicity: "annual",
  companyAsReportedCfMode: "ytd",
  companyAsReportedMetricMode: "values",
  // Source Proof bottom dock state
  proofOpen: false,
  proofTarget: null,
  proofActiveOperandIdx: -1,
  proofDocDetail: null,
  proofSectionData: null,
  proofAnchor: null,
  proofLoading: false,
  proofError: null,
  proofViewMode: "extracted", // "extracted" | "pdf"
  proofHeightPx: (() => {
    try {
      const saved = typeof localStorage !== "undefined" ? Number(localStorage.getItem("earnings_watch_proof_height")) : NaN;
      return Number.isFinite(saved) && saved >= 200 && saved <= 700 ? Math.round(saved) : 340;
    } catch {
      return 340;
    }
  })(),
  proofSeq: 0,
  hitIndex: -1,
  // Command palette state
  cmdOpen: false,
  cmdItems: [],
  cmdSelected: 0,
  cmdTimer: null,
  // Async request sequence guards
  cmdSearchSeq: 0,
  companySeq: 0,
  docsSeq: 0,
  calendarSeq: 0,
  newsSeq: 0,
  marketSeq: 0,
  latestSeq: 0,
  factsSeq: 0,
  asReportedSeq: 0,
  openDocSeq: 0,
  articleSeq: 0,
  companyAbortController: null,
  lastRenderedKey: "",
};

export function resolveSpaBase(datasetBase, pathname = "/") {
  const raw = typeof datasetBase === "string" ? datasetBase.trim() : "";
  if (raw && raw !== "{{SPA_BASE}}") {
    if (raw === "/") return "/";
    return raw.replace(/\/+$/, "") || "/";
  }
  const path = typeof pathname === "string" ? pathname : "/";
  return path.startsWith("/filings") ? "/filings" : "/";
}

let SPA_BASE =
  typeof document !== "undefined" && typeof window !== "undefined"
    ? resolveSpaBase(document.documentElement?.dataset?.spaBase, window.location.pathname)
    : "/";

export function isSafeHttpsUrl(value) {
  if (typeof value !== "string" || !value.startsWith("https://") || value.includes("#")) {
    return false;
  }
  for (let i = 0; i < value.length; i += 1) {
    const code = value.charCodeAt(i);
    if (code <= 32 || code === 127 || value[i] === "\\") return false;
  }
  try {
    const parsed = new URL(value);
    return parsed.protocol === "https:" && !parsed.username && !parsed.password && Boolean(parsed.hostname);
  } catch {
    return false;
  }
}

export function formatFamilyLabel(family) {
  const key = String(family || "").trim();
  if (FAMILY_LABELS[key]) return FAMILY_LABELS[key];
  if (!key) return "Other";
  return key
    .split("_")
    .filter(Boolean)
    .map((part) => part[0].toUpperCase() + part.slice(1))
    .join(" ");
}

export function buildFamilyPills(docs) {
  const list = Array.isArray(docs) ? docs : [];
  const counts = new Map();
  for (const d of list) {
    const fam = String(d?.form_family || "other").trim() || "other";
    counts.set(fam, (counts.get(fam) || 0) + 1);
  }
  const sorted = [...counts.entries()].sort((a, b) => {
    if (b[1] !== a[1]) return b[1] - a[1];
    const ia = FAMILY_ORDER.indexOf(a[0]);
    const ib = FAMILY_ORDER.indexOf(b[0]);
    if (ia !== -1 && ib !== -1) return ia - ib;
    if (ia !== -1) return -1;
    if (ib !== -1) return 1;
    return a[0].localeCompare(b[0]);
  });
  return [
    { key: "", label: "All", count: list.length },
    ...sorted.map(([key, count]) => ({
      key,
      label: formatFamilyLabel(key),
      count,
    })),
  ];
}

export function isComparableFamily(formFamily) {
  return COMPARABLE_FAMILIES.has(String(formFamily || ""));
}

function isUntitledDocumentSection(o) {
  return Boolean(o && o.locator === "section:document" && (!o.title || o.title === "section:document"));
}

function formatOutlineTitle(o) {
  if (!o) return "";
  if (isUntitledDocumentSection(o)) return "Cover page";
  return o.title || o.locator || "";
}

export function chooseInitialSection(outline, query = "") {
  if (!Array.isArray(outline) || !outline.length) return "";
  if (query) {
    const withHit = outline.find((o) => Number(o?.hit_count || 0) > 0);
    if (withHit) return withHit.locator;
  }
  if (isUntitledDocumentSection(outline[0]) && outline.length > 1) {
    return outline[1].locator;
  }
  return outline[0].locator;
}

function esc(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function showToast(msg) {
  const el = document.getElementById("toast");
  if (!el) return;
  el.textContent = msg;
  el.classList.remove("hidden");
  clearTimeout(showToast._t);
  showToast._t = setTimeout(() => el.classList.add("hidden"), 2200);
}

let redirectingToLogin = false;

export function createResponseCache({ ttlMs = 60_000, maxEntries = 32, nowFn = () => Date.now() } = {}) {
  const store = new Map();
  return {
    get(key) {
      const entry = store.get(key);
      if (!entry) return undefined;
      if (nowFn() - entry.ts > ttlMs) {
        store.delete(key);
        return undefined;
      }
      // Refresh LRU order
      store.delete(key);
      store.set(key, entry);
      return entry.value;
    },
    set(key, value) {
      if (store.has(key)) store.delete(key);
      store.set(key, { value, ts: nowFn() });
      while (store.size > maxEntries) {
        const oldest = store.keys().next().value;
        store.delete(oldest);
      }
    },
    delete(key) {
      store.delete(key);
    },
    clear() {
      store.clear();
    },
    get size() {
      return store.size;
    },
  };
}

const responseCache = createResponseCache({ ttlMs: 60_000, maxEntries: 40 });

function isAbortError(err) {
  return Boolean(err && (err.name === "AbortError" || err.code === 20));
}

function abortCompanyRequests() {
  if (state.companyAbortController) {
    state.companyAbortController.abort();
    state.companyAbortController = null;
  }
}

function nextCompanySignal() {
  abortCompanyRequests();
  if (typeof AbortController !== "undefined") {
    state.companyAbortController = new AbortController();
    return state.companyAbortController.signal;
  }
  return undefined;
}

export async function apiGet(path, { signal } = {}) {
  const opts = signal ? { credentials: "same-origin", signal } : { credentials: "same-origin" };
  const res = await fetch(path, opts);
  if (res.status === 401) {
    if (!redirectingToLogin) {
      redirectingToLogin = true;
      const { pathname, search } = window.location;
      const company = new URLSearchParams(search).get("company");
      const next = /^\/filings\/?$/.test(pathname) && company && /^[A-Za-z0-9_-]{1,32}$/.test(company)
        ? `/filings?company=${company}` : pathname;
      window.location.href = `/connections/login?automatic=1&next=${encodeURIComponent(next)}`;
    }
    throw new Error("Unauthorized");
  }
  if (!res.ok) {
    const err = await res.json().catch(() => ({ detail: res.statusText }));
    throw new Error(err.detail || `HTTP ${res.status}`);
  }
  return res.json();
}

async function apiGetCached(path, { signal, bypassCache = false } = {}) {
  if (!bypassCache) {
    const hit = responseCache.get(path);
    if (hit !== undefined) return hit;
  }
  const data = await apiGet(path, { signal });
  responseCache.set(path, data);
  return data;
}

function currencyPrefix(ccy) {
  if (ccy === "USD") return "$";
  if (ccy === "EUR") return "€";
  if (ccy === "GBP") return "£";
  if (ccy === "JPY" || ccy === "CNY") return "¥";
  if (ccy === "HKD") return "HK$";
  return ccy ? `${ccy} ` : "";
}

export function formatNumber(val, unit = "") {
  if (typeof val !== "number" || Number.isNaN(val)) return "—";
  const sign = val < 0 ? "-" : "";
  const abs = Math.abs(val);
  const normUnit = String(unit || "").trim();
  if (normUnit === "ratio") {
    return `${sign}${(abs * 100).toFixed(2)}%`;
  }
  if (normUnit === "%") {
    return `${sign}${abs.toFixed(2)}%`;
  }
  if (normUnit.includes("/shares")) {
    const ccy = normUnit.split("/")[0].trim();
    return `${sign}${currencyPrefix(ccy)}${abs.toFixed(2)}`;
  }
  if (normUnit === "shares") {
    return val.toLocaleString("en-US", { maximumFractionDigits: 0 });
  }
  const prefix = currencyPrefix(normUnit);
  if (abs >= 1e9) return `${sign}${prefix}${(abs / 1e9).toFixed(2)}B`;
  if (abs >= 1e6) return `${sign}${prefix}${(abs / 1e6).toFixed(1)}M`;
  if (abs >= 1e3) return `${sign}${prefix}${(abs / 1e3).toFixed(1)}K`;
  return `${sign}${prefix}${abs.toFixed(2)}`;
}

// Highlight meaningful query terms in raw (unescaped) text, then HTML-escape safely.
function highlightRaw(rawText, query) {
  const text = String(rawText ?? "");
  if (!query) return esc(text);
  const terms = [...new Set((query.match(/[A-Za-z0-9][A-Za-z0-9._-]{1,}/g) || []).map((t) => t.toLowerCase()))];
  if (!terms.length) return esc(text);
  const pattern = new RegExp(`(${terms.map((t) => t.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("|")})`, "gi");
  const parts = text.split(pattern);
  return parts
    .map((part, idx) => (idx % 2 === 1 ? `<mark class="hit">${esc(part)}</mark>` : esc(part)))
    .join("");
}

function splitMarkdownRow(rowLine) {
  const trimmed = rowLine.trim().replace(/^\|/, "").replace(/(?<!\\)\|$/, "");
  const cells = [];
  let cur = "";
  for (let idx = 0; idx < trimmed.length; idx += 1) {
    const ch = trimmed[idx];
    if (ch === "\\" && idx + 1 < trimmed.length && trimmed[idx + 1] === "|") {
      cur += "|";
      idx += 1;
    } else if (ch === "|") {
      cells.push(cur.trim());
      cur = "";
    } else {
      cur += ch;
    }
  }
  cells.push(cur.trim());
  return cells;
}

function normalizeHeadingText(text) {
  return String(text || "")
    .replace(/\*\*|__/g, "")
    .replace(/`/g, "")
    .replace(/\s+/g, " ")
    .trim()
    .toLowerCase();
}

export function buildPdfRawUrl(documentId, locator = "") {
  const base = `/api/documents/${encodeURIComponent(String(documentId || ""))}/raw`;
  const m = /^page:(\d+)$/i.exec(String(locator || "").trim());
  if (!m) return base;
  const pageNum = Number(m[1]);
  return Number.isInteger(pageNum) && pageNum >= 1 ? `${base}#page=${pageNum}` : base;
}

function escapeRegex(s) {
  return String(s).replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

function normalizeLabelWords(label) {
  return String(label || "")
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, " ")
    .trim()
    .split(/\s+/)
    .filter((w) => w.length >= 2);
}

function formatWithCommas(num, decimals = 0) {
  const fixed = Math.abs(num).toFixed(decimals);
  const [intPart, fracPart] = fixed.split(".");
  const withCommas = intPart.replace(/\B(?=(\d{3})+(?!\d))/g, ",");
  return fracPart !== undefined ? `${withCommas}.${fracPart}` : withCommas;
}

function buildCandidateNumberTokens({ printedValue = "", val = null, sourceScale = null } = {}) {
  const out = [];
  const seen = new Set();
  const add = (tok) => {
    const t = String(tok || "").trim();
    if (t && !seen.has(t)) {
      seen.add(t);
      out.push(t);
    }
  };
  if (printedValue) {
    add(printedValue);
    const cleaned = String(printedValue).trim().replace(/^[$€£¥₩]+/, "").trim();
    if (cleaned) add(cleaned);
  }
  if (typeof val === "number" && Number.isFinite(val)) {
    const scales = [];
    if (typeof sourceScale === "number" && sourceScale > 0) scales.push(sourceScale);
    for (const sc of [1, 1000, 1_000_000, 1_000_000_000]) {
      if (!scales.includes(sc) && (sc === 1 || Math.abs(val) >= sc / 10)) scales.push(sc);
    }
    for (const sc of scales) {
      const scaled = val / sc;
      const isNeg = scaled < 0;
      const isInt = Math.abs(scaled - Math.round(scaled)) < 1e-6;
      const decList = isInt ? [0] : [1, 2];
      for (const dec of decList) {
        const core = formatWithCommas(scaled, dec);
        const euCore = core.includes(",") ? core.replace(/,/g, ".") : "";
        const plain = Math.abs(scaled).toFixed(dec);
        if (isNeg) {
          add(`(${core})`);
          add(`-${core}`);
          if (euCore) {
            add(`(${euCore})`);
            add(`-${euCore}`);
          }
          add(`(${plain})`);
          add(`-${plain}`);
        }
        add(core);
        if (euCore) add(euCore);
        add(plain);
      }
    }
  }
  return out;
}

function findTokenSpanInText(text, tokens) {
  const str = String(text ?? "");
  for (const tok of tokens) {
    // Require non-digit / non-comma boundary so "14" never matches inside "14,820"
    const re = new RegExp(`(?<![0-9,.])${escapeRegex(tok)}(?![0-9,.])`);
    const m = re.exec(str);
    if (m) return { start: m.index, end: m.index + m[0].length, match: m[0] };
  }
  return null;
}

function lineLabelScore(lineText, labelWords) {
  if (!labelWords.length) return 0;
  const low = String(lineText || "").toLowerCase();
  let hits = 0;
  for (const w of labelWords) {
    if (low.includes(w)) hits += 1;
  }
  return hits / labelWords.length;
}

export function isPdfLayoutMarkdown(rawMd, { isPdfLayout = false } = {}) {
  const s = String(rawMd || "");
  if (/(?:^|\n)\s*\|?[\s:-]+\|[\s|:-]*(?:\n|$)/.test(s)) return false;
  if (isPdfLayout) return true;
  if (/^\s*<!--\s*page:\s*\d+\s*-->/i.test(s)) {
    const body = s.replace(/<!--\s*page:[^>]*-->/gi, "");
    if (/(?:^|\n)#{1,6}\s+/.test(body) || /(?:^|\n)\s*[-*]\s+/.test(body) || /(?:^|\n)\s*\d+\.\s+/.test(body)) {
      return false;
    }
    return true;
  }
  return false;
}

function renderPdfLayoutPre(strippedMd, query = "", highlightTarget = null) {
  const lines = String(strippedMd || "").split("\n");
  const tokens = highlightTarget ? buildCandidateNumberTokens(highlightTarget) : [];
  const labelWords = highlightTarget ? normalizeLabelWords(highlightTarget.label) : [];

  let bestLineIdx = -1;
  let bestSpan = null;
  let bestScore = -1;

  if (tokens.length) {
    for (let idx = 0; idx < lines.length; idx += 1) {
      const span = findTokenSpanInText(lines[idx], tokens);
      if (!span) continue;
      // Check current line + previous line for wrapped labels
      const prevLine = idx > 0 ? lines[idx - 1] : "";
      const lScore = Math.max(
        lineLabelScore(lines[idx], labelWords),
        lineLabelScore(`${prevLine} ${lines[idx]}`, labelWords) * 0.9
      );
      const exactPrintedBonus =
        highlightTarget.printedValue && span.match === String(highlightTarget.printedValue).trim()
          ? 2
          : 0;
      const total = exactPrintedBonus + lScore * 4;
      if (total > bestScore) {
        bestScore = total;
        bestLineIdx = idx;
        bestSpan = span;
      }
    }
  }

  const renderedLines = lines.map((line, idx) => {
    if (idx === bestLineIdx && bestSpan) {
      const before = esc(line.slice(0, bestSpan.start));
      const hit = esc(line.slice(bestSpan.start, bestSpan.end));
      const after = esc(line.slice(bestSpan.end));
      return `<span class="pdf-line pdf-line-hit">${before}<mark class="proof-hit">${hit}</mark>${after}</span>`;
    }
    return `<span class="pdf-line">${query ? highlightRaw(line, query) : esc(line)}</span>`;
  });

  return `<pre class="pdf-layout-pre">${renderedLines.join("\n")}</pre>`;
}

export function buildProofReconciliation({
  printedValue = "",
  sourceScale = null,
  unit = "",
  val = null,
  displayedText = "",
} = {}) {
  const ccy = String(unit || "").trim();
  const scaleTag = (() => {
    if (sourceScale === 1000) return ccy ? `${ccy}'000` : "thousands";
    if (sourceScale === 1_000_000) return ccy ? `${ccy}m` : "millions";
    if (sourceScale === 1_000_000_000) return ccy ? `${ccy}bn` : "billions";
    return ccy;
  })();
  const disp = String(displayedText || "").trim();
  const pv = String(printedValue || "").trim();
  if (pv) {
    const left = scaleTag ? `Printed ${pv} (${scaleTag})` : `Printed ${pv}`;
    return disp ? `${left} → ${disp}` : left;
  }
  if (typeof val === "number" && Number.isFinite(val)) {
    const rawFmt = val.toLocaleString("en-US", { maximumFractionDigits: 2 });
    const left = ccy ? `Reported ${rawFmt} ${ccy}` : `Reported ${rawFmt}`;
    return disp ? `${left} → ${disp}` : left;
  }
  return disp ? `Displayed ${disp}` : "";
}

export function isComparativeSource({ filingPeriodEnd = "", periodEnd = "" } = {}) {
  const fp = String(filingPeriodEnd || "").trim().slice(0, 10);
  const pe = String(periodEnd || "").trim().slice(0, 10);
  if (!/^\d{4}-\d{2}-\d{2}$/.test(fp) || !/^\d{4}-\d{2}-\d{2}$/.test(pe)) return false;
  return fp > pe;
}

export function serializeProofParam({ documentId = "", locator = "", rowKey = "", period = "" } = {}) {
  if (!documentId) return "";
  return [documentId, locator || "", rowKey || "", period || ""]
    .map((p) => encodeURIComponent(String(p)))
    .join("|");
}

export function parseProofParam(raw) {
  const s = String(raw || "").trim();
  if (!s) return null;
  const parts = s.split("|").map((p) => {
    try {
      return decodeURIComponent(p);
    } catch {
      return p;
    }
  });
  if (!parts[0]) return null;
  return {
    documentId: parts[0],
    locator: parts[1] || "",
    rowKey: parts[2] || "",
    period: parts[3] || "",
  };
}

// Safe Markdown -> HTML renderer with copyable financial table cards.
export function renderMarkdown(md, query = "", sectionTitle = "", opts = {}) {
  const rawMd = String(md || "").replace(/\r\n/g, "\n");
  const stripped = rawMd.replace(/<!--\s*page:[^>]*-->/gi, "");
  const highlightTarget = opts?.highlightTarget || null;

  if (isPdfLayoutMarkdown(rawMd, { isPdfLayout: Boolean(opts?.isPdfLayout) })) {
    return renderPdfLayoutPre(stripped.trim(), query, highlightTarget);
  }

  const lines = stripped.split("\n");
  const out = [];
  let i = 0;
  let tableIdx = 0;
  let firstBlockChecked = false;
  const normSectionTitle = normalizeHeadingText(sectionTitle);
  const targetTokens = highlightTarget ? buildCandidateNumberTokens(highlightTarget) : [];
  const targetLabelWords = highlightTarget ? normalizeLabelWords(highlightTarget.label) : [];
  let tableHitMatched = false;
  const paraEntries = [];

  const inline = (text) => {
    const tokens = String(text ?? "").split(/(\*\*[^*]+\*\*|`[^`]+`|\[[^\]]+\]\([^)]+\))/g);
    return tokens
      .map((tok) => {
        if (tok.startsWith("**") && tok.endsWith("**") && tok.length > 4) {
          return `<strong>${highlightRaw(tok.slice(2, -2), query)}</strong>`;
        }
        if (tok.startsWith("`") && tok.endsWith("`") && tok.length > 2) {
          return `<code class="mono">${highlightRaw(tok.slice(1, -1), query)}</code>`;
        }
        const lm = /^\[([^\]]+)\]\(([^)]+)\)$/.exec(tok);
        if (lm) {
          const label = lm[1];
          const url = lm[2].trim();
          if (isSafeHttpsUrl(url)) {
            return `<a href="${esc(url)}" target="_blank" rel="noopener noreferrer">${highlightRaw(label, query)}</a>`;
          }
          return highlightRaw(label, query);
        }
        return highlightRaw(tok, query);
      })
      .join("");
  };

  while (i < lines.length) {
    const line = lines[i];
    if (!line.trim()) {
      i += 1;
      continue;
    }
    // Markdown table block
    if (line.includes("|") && i + 1 < lines.length && /^\s*\|?[\s:-]+\|[\s|:-]*$/.test(lines[i + 1])) {
      firstBlockChecked = true;
      const headers = splitMarkdownRow(line);
      i += 2;
      const rows = [];
      while (i < lines.length && lines[i].includes("|") && lines[i].trim()) {
        rows.push(splitMarkdownRow(lines[i]));
        i += 1;
      }
      const curTableIdx = tableIdx++;
      const tid = `fin-table-${curTableIdx}`;
      let bestRow = -1;
      let bestCol = -1;
      let bestSpan = null;
      if (
        highlightTarget &&
        Number.isInteger(highlightTarget.tableIdx) &&
        Number.isInteger(highlightTarget.rowIdx) &&
        Number.isInteger(highlightTarget.colIdx) &&
        highlightTarget.tableIdx === curTableIdx &&
        highlightTarget.rowIdx >= 0 &&
        highlightTarget.rowIdx < rows.length &&
        highlightTarget.colIdx >= 0 &&
        highlightTarget.colIdx < headers.length
      ) {
        bestRow = highlightTarget.rowIdx;
        bestCol = highlightTarget.colIdx;
        const exactCell = String(rows[bestRow][bestCol] ?? "");
        bestSpan = { start: 0, end: exactCell.length, match: exactCell };
        tableHitMatched = true;
      } else if (!tableHitMatched && targetTokens.length) {
        let bestScore = -1;
        for (let rIdx = 0; rIdx < rows.length; rIdx += 1) {
          const row = rows[rIdx];
          const lScore = lineLabelScore(row[0] ?? "", targetLabelWords);
          for (let cIdx = 1; cIdx < headers.length; cIdx += 1) {
            const cellText = String(row[cIdx] ?? "");
            const span = findTokenSpanInText(cellText, targetTokens);
            if (!span) continue;
            const exactBonus =
              highlightTarget.printedValue &&
              span.match === String(highlightTarget.printedValue).trim()
                ? 2
                : 0;
            const score = exactBonus + lScore * 4;
            if (score > bestScore) {
              bestScore = score;
              bestRow = rIdx;
              bestCol = cIdx;
              bestSpan = span;
            }
          }
        }
        if (bestRow >= 0) tableHitMatched = true;
      }
      const thead = `<tr>${headers.map((h) => `<th>${inline(h)}</th>`).join("")}</tr>`;
      const tbody = rows
        .map((r, rIdx) => {
          const rowCls = rIdx === bestRow ? ' class="proof-row-hit"' : "";
          const cells = headers
            .map((_, cIdx) => {
              const rawCell = String(r[cIdx] ?? "");
              if (rIdx === bestRow && cIdx === bestCol && bestSpan) {
                const before = esc(rawCell.slice(0, bestSpan.start));
                const hit = esc(rawCell.slice(bestSpan.start, bestSpan.end));
                const after = esc(rawCell.slice(bestSpan.end));
                return `<td class="proof-cell-hit">${before}<mark class="proof-hit">${hit}</mark>${after}</td>`;
              }
              return `<td>${inline(rawCell)}</td>`;
            })
            .join("");
          return `<tr${rowCls}>${cells}</tr>`;
        })
        .join("");
      out.push(`
        <div class="table-card" data-table-id="${tid}">
          <div class="table-card-head">
            <span>Table · ${rows.length} rows × ${headers.length} cols</span>
            <div class="toolbar-actions">
              <button type="button" class="btn btn-xs" data-copy-table="${tid}" data-delim=",">Copy CSV</button>
              <button type="button" class="btn btn-xs" data-copy-table="${tid}" data-delim="\t">Copy Excel</button>
            </div>
          </div>
          <div class="table-scroll">
            <table class="fin-table" id="${tid}"><thead>${thead}</thead><tbody>${tbody}</tbody></table>
          </div>
        </div>
      `);
      continue;
    }
    // Headings (h1-h6)
    const hm = /^(#{1,6})\s+(.+)$/.exec(line);
    if (hm) {
      const headingText = hm[2].trim();
      if (!firstBlockChecked) {
        firstBlockChecked = true;
        if (normSectionTitle && normalizeHeadingText(headingText) === normSectionTitle) {
          i += 1;
          continue;
        }
      }
      const lvl = hm[1].length;
      out.push(`<h${lvl}>${inline(headingText)}</h${lvl}>`);
      i += 1;
      continue;
    }
    // Bullet list
    if (/^\s*[-*]\s+/.test(line)) {
      firstBlockChecked = true;
      const items = [];
      while (i < lines.length && /^\s*[-*]\s+/.test(lines[i])) {
        items.push(`<li>${inline(lines[i].replace(/^\s*[-*]\s+/, ""))}</li>`);
        i += 1;
      }
      out.push(`<ul>${items.join("")}</ul>`);
      continue;
    }
    // Ordered list
    if (/^\s*\d+\.\s+/.test(line)) {
      firstBlockChecked = true;
      const items = [];
      while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i])) {
        items.push(`<li>${inline(lines[i].replace(/^\s*\d+\.\s+/, ""))}</li>`);
        i += 1;
      }
      out.push(`<ol>${items.join("")}</ol>`);
      continue;
    }
    // Paragraph
    firstBlockChecked = true;
    const para = [];
    while (
      i < lines.length &&
      lines[i].trim() &&
      !/^#{1,6}\s+/.test(lines[i]) &&
      !/^\s*[-*]\s+/.test(lines[i]) &&
      !/^\s*\d+\.\s+/.test(lines[i]) &&
      !(lines[i].includes("|") && i + 1 < lines.length && /^\s*\|?[\s:-]+\|[\s|:-]*$/.test(lines[i + 1]))
    ) {
      para.push(lines[i]);
      i += 1;
    }
    const paraText = para.join(" ");
    paraEntries.push({ outIdx: out.length, text: paraText });
    out.push(`<p>${inline(paraText)}</p>`);
  }

  // Fallback for div-based ESEF / non-table Markdown: highlight printed token closest to row label
  if (highlightTarget && !tableHitMatched && targetTokens.length && paraEntries.length) {
    let bestEntry = null;
    let bestSpan = null;
    let bestScore = -1;
    for (let idx = 0; idx < paraEntries.length; idx += 1) {
      const entry = paraEntries[idx];
      const span = findTokenSpanInText(entry.text, targetTokens);
      if (!span) continue;
      let ctxText = entry.text;
      if (idx > 0) ctxText = `${paraEntries[idx - 1].text} ${ctxText}`;
      if (idx > 1) ctxText = `${paraEntries[idx - 2].text} ${ctxText}`;
      const lScore = lineLabelScore(ctxText, targetLabelWords);
      const exactBonus =
        highlightTarget.printedValue &&
        span.match === String(highlightTarget.printedValue).trim()
          ? 2
          : 0;
      const score = exactBonus + lScore * 4;
      if (score > bestScore) {
        bestScore = score;
        bestEntry = entry;
        bestSpan = span;
      }
    }
    if (bestEntry && bestSpan) {
      const raw = bestEntry.text;
      const before = inline(raw.slice(0, bestSpan.start));
      const hit = esc(raw.slice(bestSpan.start, bestSpan.end));
      const after = inline(raw.slice(bestSpan.end));
      out[bestEntry.outIdx] = `<p>${before}<mark class="proof-hit">${hit}</mark>${after}</p>`;
    }
  }

  return out.join("\n");
}

export function tableToDelimited(tableEl, delim) {
  const rows = [...tableEl.querySelectorAll("tr")];
  const groupLabelCell = tableEl.querySelector("tr[data-export-skip='1'] th[rowspan]");
  const groupLabelText = groupLabelCell ? groupLabelCell.textContent.trim() : "";
  return rows
    .filter((tr) => tr.dataset?.exportSkip !== "1")
    .map((tr) => {
      const cells = [...tr.querySelectorAll("th,td")].map(
        (cell) => cell.dataset?.exportLabel || cell.textContent.trim()
      );
      if (tr.classList?.contains("fin-subperiod-row") && groupLabelText) {
        cells.unshift(groupLabelText);
      }
      return cells
        .map((text) => {
          if (delim === "," && (text.includes(",") || text.includes('"') || text.includes("\n"))) {
            return `"${text.replace(/"/g, '""')}"`;
          }
          return text;
        })
        .join(delim);
    })
    .join("\n");
}

function updateUrl(replace = false) {
  let url = SPA_BASE;
  if (state.view === "reader" && state.docId) {
    const params = new URLSearchParams();
    if (state.activeLocator) params.set("loc", state.activeLocator);
    if (state.activeQuery) params.set("q", state.activeQuery);
    const qs = params.toString();
    url = `/d/${encodeURIComponent(state.docId)}${qs ? `?${qs}` : ""}`;
  } else if (state.view === "xbrl") {
    url = `${SPA_BASE}?view=xbrl${state.selectedCompany ? `&company=${encodeURIComponent(state.selectedCompany)}` : ""}`;
  } else if (state.bankCompsActive) {
    url = `${SPA_BASE}?view=bank-comps`;
  } else if (state.unknownCompany) {
    url = `${SPA_BASE}?company=${encodeURIComponent(state.unknownCompany)}`;
  } else if (state.selectedCompany) {
    const params = new URLSearchParams({ company: state.selectedCompany });
    if (state.companyTab && state.companyTab !== "filings") {
      params.set("tab", state.companyTab);
    }
    if (state.familyFilter) {
      params.set("family", state.familyFilter);
    }
    if (state.companyTab === "financials" && state.proofOpen && state.proofTarget?.documentId) {
      const encoded = serializeProofParam(state.proofTarget);
      if (encoded) params.set("proof", encoded);
    }
    url = `${SPA_BASE}?${params.toString()}`;
  } else {
    const params = new URLSearchParams();
    if (state.familyFilter) params.set("family", state.familyFilter);
    const qs = params.toString();
    url = qs ? `${SPA_BASE}?${qs}` : SPA_BASE;
  }
  if (replace) history.replaceState(null, "", url);
  else history.pushState(null, "", url);
}

function syncNavTabs() {
  document.querySelectorAll("button.nav-tab[data-view]").forEach((btn) => {
    const active = btn.dataset.view === state.view;
    btn.classList.toggle("active", active);
    btn.setAttribute("aria-pressed", active ? "true" : "false");
  });
  const label = document.getElementById("cmd-trigger-label");
  if (!label) return;
  if (state.activeQuery) {
    label.innerHTML = `Search: <strong class="cmd-query-active">${esc(state.activeQuery)}</strong>`;
  } else {
    label.textContent = `Search ${state.me ? state.me.total_documents.toLocaleString() : ""} filings, tickers, phrases…`;
  }
}

/* ==================== SUITE SWITCHER ==================== */
function createSuiteMark(label, small = false) {
  const text = String(label || "").trim() || "?";
  const bytes = new TextEncoder().encode(text.toLowerCase());
  let sum = 0;
  for (const b of bytes) sum += b;
  const hue = sum % 9;
  const span = document.createElement("span");
  span.className = `suite-mark${hue ? ` h${hue}` : ""}${small ? " sm" : ""}`;
  span.setAttribute("aria-hidden", "true");
  span.textContent = text[0];
  return span;
}

function renderSuiteSwitcher(suite) {
  const nav = document.getElementById("suite-nav");
  const menu = document.getElementById("suite-menu");
  const brandSub = document.getElementById("brand-sub");
  if (!nav || !menu) return;

  menu.replaceChildren();
  if (!suite || !Array.isArray(suite.links)) {
    nav.hidden = true;
    return;
  }
  if (brandSub && typeof suite.name === "string" && suite.name.trim()) {
    brandSub.textContent = suite.name.trim();
  }

  const validLinks = suite.links.filter(
    (link) =>
      link &&
      typeof link.label === "string" &&
      link.label.trim() &&
      isSafeHttpsUrl(link.url)
  );
  const others = validLinks.filter((link) => !link.current);
  if (!others.length) {
    nav.hidden = true;
    return;
  }

  const sections = new Map();
  for (const link of validLinks) {
    const sec = typeof link.section === "string" ? link.section.trim() : "";
    if (!sections.has(sec)) sections.set(sec, []);
    sections.get(sec).push(link);
  }

  for (const [section, links] of sections.entries()) {
    if (section) {
      const h2 = document.createElement("h2");
      h2.textContent = section;
      menu.appendChild(h2);
    }
    const ul = document.createElement("ul");
    for (const link of links) {
      const li = document.createElement("li");
      const a = document.createElement("a");
      a.href = link.url;
      if (link.current) a.setAttribute("aria-current", "page");
      a.appendChild(createSuiteMark(link.label, true));
      const textWrap = document.createElement("span");
      const title = document.createElement("b");
      title.textContent = link.label.trim();
      textWrap.appendChild(title);
      if (typeof link.description === "string" && link.description.trim()) {
        const desc = document.createElement("small");
        desc.textContent = link.description.trim();
        textWrap.appendChild(desc);
      }
      a.appendChild(textWrap);
      li.appendChild(a);
      ul.appendChild(li);
    }
    menu.appendChild(ul);
  }
  nav.hidden = false;
}

/* ==================== COMPANIES MATRIX & LATEST FEED ==================== */
function maxAllowedFilingDateIso() {
  return new Date(Date.now() + 86400 * 1000).toISOString().slice(0, 10);
}

async function loadLatestFeed({ replaceUrl = false, keepFamily = false } = {}) {
  const reqId = ++state.latestSeq;
  ++state.companySeq;
  ++state.docsSeq;
  ++state.asReportedSeq;
  ++state.factsSeq;
  ++state.calendarSeq;
  ++state.newsSeq;
  ++state.marketSeq;
  abortCompanyRequests();
  state.view = "companies";
  state.bankCompsActive = false;
  state.selectedCompany = null;
  state.unknownCompany = null;
  state.mobileShowList = false;
  state.activeArticle = null;
  state.articleLoading = false;
  if (!keepFamily) state.familyFilter = "";
  state.latestLoading = true;
  updateUrl(replaceUrl);
  renderCompaniesView({ resetMatrixScroll: true });
  try {
    const data = await apiGet("/api/documents?exclude_family=webcast&limit=100");
    if (reqId !== state.latestSeq) return;
    const cutoff = maxAllowedFilingDateIso();
    state.latestDocs = (data.documents || []).filter((d) => {
      const fdate = String(d?.filing_date || "").slice(0, 10);
      return !fdate || fdate <= cutoff;
    });
  } catch (err) {
    if (reqId !== state.latestSeq) return;
    state.latestDocs = [];
    showToast(`Failed to load latest filings: ${err.message}`);
  } finally {
    if (reqId === state.latestSeq) {
      state.latestLoading = false;
      renderCompaniesView();
    }
  }
}

async function selectCompany(
  sourceKey,
  { replaceUrl = true, keepFamily = false, explicitTab = "", force = false } = {}
) {
  if (
    !force &&
    !explicitTab &&
    state.view === "companies" &&
    state.selectedCompany === sourceKey &&
    !state.unknownCompany
  ) {
    if (state.mobileShowList) {
      state.mobileShowList = false;
      renderCompaniesView();
    }
    return;
  }

  ++state.companySeq;
  ++state.docsSeq;
  ++state.asReportedSeq;
  ++state.factsSeq;
  ++state.calendarSeq;
  ++state.newsSeq;
  ++state.marketSeq;
  const signal = nextCompanySignal();

  const switchingCompany = state.selectedCompany !== sourceKey;
  state.view = "companies";
  state.bankCompsActive = false;
  state.selectedCompany = sourceKey;
  state.unknownCompany = null;
  state.mobileShowList = false;
  if (!keepFamily && switchingCompany) {
    state.familyFilter = "";
  }
  const activeComp = findCompany(sourceKey);
  const hasDocs = Number(activeComp?.document_count || 0) > 0;
  if (explicitTab) {
    state.companyTab = defaultCompanyTab(activeComp, explicitTab);
  } else if (!hasDocs) {
    if (switchingCompany || state.companyTab === "filings" || state.companyTab === "financials") {
      state.companyTab = "events";
    }
  } else if (state.companyTab === "financials" && !hasCompanyFinancials(activeComp)) {
    state.companyTab = "filings";
  }

  state.companyDocs = [];
  state.companyDocsSourceKey = null;
  state.companyDocsError = null;
  state.companyDocsLoading = false;
  state.companyCalendar = null;
  state.companyNews = null;
  state.companyMarket = activeComp?.market ? { summary: activeComp.market } : null;
  state.marketChartLoading = false;
  state.companyCapitalReturns = null;
  state.companyFinSubtab = "pnl";
  state.companyFinChartKeys = [];
  state.companyAsReported = null;
  state.companyAsReportedSourceKey = null;
  state.companyAsReportedError = null;
  state.companyAsReportedLoading = false;
  state.companyAsReportedMetricMode = "values";
  state.companyFacts = null;
  state.companyFactsSourceKey = null;
  state.companyFactsLoading = false;
  state.activeArticle = null;
  state.articleLoading = false;
  ++state.proofSeq;
  state.proofOpen = false;
  state.proofTarget = null;
  state.proofActiveOperandIdx = -1;
  state.proofDocDetail = null;
  state.proofSectionData = null;
  state.proofLoading = false;
  state.proofError = null;

  updateUrl(replaceUrl);

  const tasks = [];
  if (state.companyTab === "filings") {
    tasks.push(loadCompanyDocs(sourceKey, { signal, bypassCache: force, resetMatrixScroll: true }));
  } else if (state.companyTab === "financials") {
    tasks.push(
      loadCompanyFinancialsForTab(sourceKey, { signal, bypassCache: force, resetMatrixScroll: true })
    );
  } else if (state.companyTab === "events") {
    tasks.push(
      loadCompanyEventsTab(sourceKey, { signal, bypassCache: force, resetMatrixScroll: true })
    );
  } else if (state.companyTab === "news") {
    tasks.push(loadCompanyNews(sourceKey, { signal, bypassCache: force, resetMatrixScroll: true }));
  } else {
    renderCompaniesView({ resetMatrixScroll: true });
  }

  if (state.marketChartOpen && state.companyTab !== "events") {
    tasks.push(loadCompanyMarketRange(sourceKey, state.marketRange, { signal, bypassCache: force }));
  }

  await Promise.allSettled(tasks);
}

function findCompany(sourceKey) {
  const byKey = (c) => c.source_key === sourceKey;
  return state.companies.find(byKey) || state.peers.find(byKey) || null;
}

/** Companies for the rail. Peers appear in their own list, or when a typed filter names them. */
export function railCompanies(companies, peers, scope, filterVal) {
  if (scope === "peers") return peers;
  if (scope === "holdings") return companies.filter((c) => Boolean(c.is_holding));
  if (scope === "watchlist") return companies.filter((c) => Boolean(c.is_watchlist));
  return filterVal ? [...companies, ...peers] : companies;
}

function renderCompanyListItems(filterVal) {
  const scopeFiltered = railCompanies(state.companies, state.peers, state.railScope, filterVal);
  const filtered = scopeFiltered.filter(
    (c) =>
      !filterVal ||
      String(c.name || "").toLowerCase().includes(filterVal) ||
      String(c.ticker || "").toLowerCase().includes(filterVal) ||
      String(c.source_key || "").toLowerCase().includes(filterVal)
  );
  const isLatestActive = state.selectedCompany === null && !state.unknownCompany && !state.bankCompsActive;
  const showLatestRow = state.railScope === "all" && (!filterVal || "latest all companies".includes(filterVal));
  const showBankCompsRow =
    state.railScope === "all" && (!filterVal || "bank comps peers scatter".includes(filterVal));
  const latestRow = showLatestRow
    ? `
      <div class="company-row company-row-latest ${isLatestActive ? "active" : ""}" data-select-latest="1">
        <div>
          <div class="company-row-title">Latest</div>
          <div class="company-row-sub">Latest · All companies</div>
        </div>
        <div class="company-row-right">
          <span class="badge badge-muted">Feed</span>
        </div>
      </div>
    `
    : "";
  const bankCompsRow = showBankCompsRow
    ? `
      <div class="company-row company-row-latest ${state.bankCompsActive ? "active" : ""}" data-select-bank-comps="1">
        <div>
          <div class="company-row-title">Bank Comps</div>
          <div class="company-row-sub">P/TBV vs. RoTBV · Peer table</div>
        </div>
        <div class="company-row-right">
          <span class="badge badge-muted">Peers</span>
        </div>
      </div>
    `
    : "";
  const activeComp = state.selectedCompany
    ? findCompany(state.selectedCompany)
    : null;
  const companyRows = filtered
    .map(
      (c) => `
    <div class="company-row ${activeComp && c.source_key === activeComp.source_key ? "active" : ""}" data-select-company="${esc(c.source_key)}">
      <div>
        <div class="company-row-title">${esc(c.ticker || c.source_key)}</div>
        <div class="company-row-sub">${esc(c.name)}</div>
      </div>
      <div class="company-row-right">
        ${c.is_peer && state.railScope !== "peers" ? `<span class="badge badge-muted">Peer</span>` : ""}
        ${
          c.market && c.market.close != null
            ? `<span class="rail-mkt">
                <span class="mono">${esc(formatMarketPrice(c.market.close, c.market.currency))}</span>
                ${
                  c.market.change_1d_pct != null
                    ? `<span class="mkt-delta ${c.market.change_1d_pct >= 0 ? "pos" : "neg"}">${esc(formatSignedPct(c.market.change_1d_pct))}</span>`
                    : ""
                }
              </span>`
            : ""
        }
        ${
          Number(c.document_count || 0) > 0
            ? `<span class="badge badge-blue">${c.document_count}</span>`
            : `<span class="badge badge-muted">Events</span>`
        }
        ${renderCompanyFinancialsBadgeHtml(c)}
      </div>
    </div>
  `
    )
    .join("");
  return latestRow + bankCompsRow + companyRows;
}

async function loadBankComps({ replaceUrl = false, bypassCache = false } = {}) {
  const reqId = ++state.bankCompsSeq;
  abortCompanyRequests();
  state.view = "companies";
  state.bankCompsActive = true;
  state.selectedCompany = null;
  state.unknownCompany = null;
  state.mobileShowList = false;
  state.proofOpen = false;
  state.bankCompsLoading = true;
  state.bankCompsError = null;
  updateUrl(replaceUrl);
  renderCompaniesView({ resetMatrixScroll: true });
  try {
    const data = await apiGetCached("/api/banks/comps", { bypassCache });
    if (reqId !== state.bankCompsSeq || !state.bankCompsActive) return;
    state.bankComps = data;
    state.bankCompsLoading = false;
    renderCompaniesView();
  } catch (err) {
    if (reqId !== state.bankCompsSeq || !state.bankCompsActive) return;
    state.bankCompsError = err?.message || "Failed to load bank comps";
    state.bankCompsLoading = false;
    renderCompaniesView();
  }
}

/**
 * Where the names of chart points go: beside the point where there is room, so that no name covers
 * another name or point. Points marked `first` choose before the others. Points without room stay
 * unnamed; their tooltip and the table have the name.
 */
export function placeScatterLabels(points, { left, right, top, bottom, radius = 5, charW = 7, lineH = 11 }) {
  const boxes = points.map((p) => ({ x1: p.cx - radius, x2: p.cx + radius, y1: p.cy - radius, y2: p.cy + radius }));
  const near = radius + 3;
  const far = near + lineH;
  const crowding = (p) => points.filter((o) => Math.hypot(o.cx - p.cx, o.cy - p.cy) < 60).length;
  const order = points.map((p, i) => ({ p, i, c: crowding(p) }))
    .sort((a, b) => Number(Boolean(b.p.first)) - Number(Boolean(a.p.first)) || a.c - b.c || a.i - b.i);
  const placed = new Array(points.length).fill(null);
  for (const { p, i } of order) {
    const w = String(p.label).length * charW;
    // [x, baseline y, anchor]
    const spots = [
      [p.cx + near, p.cy + 4, "start"],
      [p.cx - near, p.cy + 4, "end"],
      [p.cx, p.cy - near, "middle"],
      [p.cx, p.cy + near + lineH - 3, "middle"],
      [p.cx + 4, p.cy - near, "start"],
      [p.cx + 4, p.cy + near + lineH - 3, "start"],
      [p.cx - 4, p.cy - near, "end"],
      [p.cx - 4, p.cy + near + lineH - 3, "end"],
      [p.cx, p.cy - far, "middle"],
      [p.cx, p.cy + far + lineH - 3, "middle"],
    ];
    for (const [x, y, anchor] of spots) {
      const x1 = anchor === "start" ? x : anchor === "end" ? x - w : x - w / 2;
      const box = { x1, x2: x1 + w, y1: y - lineH + 2, y2: y + 2 };
      if (box.x1 < left || box.x2 > right || box.y1 < top || box.y2 > bottom) continue;
      if (boxes.some((b, k) => k !== i && b.x1 < box.x2 && b.x2 > box.x1 && b.y1 < box.y2 && b.y2 > box.y1)) continue;
      boxes.push(box);
      placed[i] = { x, y, anchor };
      break;
    }
  }
  return placed;
}

export function renderBankCompsScatterSvg(banks, width = 680) {
  const pts = (Array.isArray(banks) ? banks : []).filter(
    (b) =>
      b &&
      typeof b.rotbv_pct === "number" &&
      Number.isFinite(b.rotbv_pct) &&
      typeof b.p_to_tbv === "number" &&
      Number.isFinite(b.p_to_tbv) &&
      b.p_to_tbv > 0
  );
  if (pts.length < 2) return "";
  const W = Math.round(Math.max(300, Math.min(1400, Number(width) || 680)));
  const H = 320;
  const padL = 52;
  const padR = 26;
  const padT = 18;
  const padB = 34;
  const plotW = W - padL - padR;
  const plotH = H - padT - padB;

  const xs = pts.map((p) => p.rotbv_pct);
  const ys = pts.map((p) => p.p_to_tbv);
  const minX = Math.max(0, Math.floor(Math.min(...xs) - 2));
  const maxX = Math.ceil(Math.max(...xs) + 2);
  const minY = Math.max(0, Math.floor((Math.min(...ys) - 0.15) * 10) / 10);
  const maxY = Math.ceil((Math.max(...ys) + 0.2) * 10) / 10;
  const spanX = Math.max(1, maxX - minX);
  const spanY = Math.max(0.2, maxY - minY);
  const xFor = (v) => padL + ((v - minX) / spanX) * plotW;
  const yFor = (v) => padT + plotH - ((v - minY) / spanY) * plotH;

  // Simple OLS regression line (P/TBV vs RoTBV)
  const n = pts.length;
  const meanX = xs.reduce((a, b) => a + b, 0) / n;
  const meanY = ys.reduce((a, b) => a + b, 0) / n;
  let num = 0;
  let den = 0;
  for (let i = 0; i < n; i += 1) {
    num += (xs[i] - meanX) * (ys[i] - meanY);
    den += (xs[i] - meanX) ** 2;
  }
  let trendHtml = "";
  if (den > 1e-6) {
    const slope = num / den;
    const intercept = meanY - slope * meanX;
    const y1 = Math.max(minY, Math.min(maxY, intercept + slope * minX));
    const y2 = Math.max(minY, Math.min(maxY, intercept + slope * maxX));
    trendHtml = `<line x1="${xFor(minX).toFixed(1)}" y1="${yFor(y1).toFixed(1)}" x2="${xFor(maxX).toFixed(1)}" y2="${yFor(y2).toFixed(1)}" stroke="var(--accent)" stroke-width="1.5" stroke-dasharray="4,4" opacity="0.7" />`;
  }

  const yTicks = [minY, minY + spanY / 2, maxY];
  const xTicks = [minX, minX + spanX / 2, maxX];
  const gridHtml = [
    ...yTicks.map(
      (yv) =>
        `<line x1="${padL}" y1="${yFor(yv).toFixed(1)}" x2="${W - padR}" y2="${yFor(yv).toFixed(1)}" stroke="var(--rule)" stroke-dasharray="2,3" />
         <text x="${padL - 8}" y="${(yFor(yv) + 4).toFixed(1)}" text-anchor="end" fill="var(--ink-3)" font-size="10">${yv.toFixed(2)}x</text>`
    ),
    ...xTicks.map(
      (xv) =>
        `<text x="${xFor(xv).toFixed(1)}" y="${H - 16}" text-anchor="middle" fill="var(--ink-3)" font-size="10">${xv.toFixed(0)}%</text>`
    ),
  ].join("");

  const spots = placeScatterLabels(
    pts.map((p) => ({ cx: xFor(p.rotbv_pct), cy: yFor(p.p_to_tbv), label: p.ticker || p.source_key, first: p.followed === true })),
    { left: padL, right: W - 2, top: 2, bottom: H - padB + 6 }
  );
  const omittedCount = (Array.isArray(banks) ? banks.length : 0) - pts.length;
  const dotsHtml = pts
    .map((p, i) => {
      const cx = xFor(p.rotbv_pct);
      const cy = yFor(p.p_to_tbv);
      const spot = spots[i];
      const name = spot
        ? `<text x="${spot.x.toFixed(1)}" y="${spot.y.toFixed(1)}" text-anchor="${spot.anchor}" fill="var(--ink)" font-size="10.5" font-weight="600">${esc(p.ticker || p.source_key)}</text>`
        : "";
      const tbvNote = p.intangibles_carried_from ? ` (intangibles ${p.intangibles_carried_from})` : "";
      const rotbvNote = p.opening_tbv_date && p.bs_period_end ? ` (${p.opening_tbv_date}→${p.bs_period_end})` : "";
      const incDate = ordinaryIncomeDate(p);
      const coePart =
        p.implied_coe_pct != null
          ? `Implied CoE (g=0%, full payout) ${p.implied_coe_pct.toFixed(1)}%${incDate ? ` (${incDate})` : ""}`
          : p.pe_ltm_nm
            ? `Implied CoE n/m (${p.income_warning || "non-positive ordinary earnings"})`
            : p.income_warning
              ? `Implied CoE withheld (${p.income_warning})`
              : "";
      const cet1Part =
        p.cet1_scope === "not_applicable" && p.cet1_ratio_pct == null
          ? "CET1 N/A"
          : p.cet1_ratio_pct != null
            ? `CET1 ${p.cet1_ratio_pct.toFixed(2)}% (${cet1Source(p)})`
            : "";
      const tip = [
        `${p.name} (${p.ticker}): P/TBV ${p.p_to_tbv.toFixed(2)}x${tbvNote}`,
        `RoTBV ${p.rotbv_pct.toFixed(1)}%${rotbvNote}`,
        coePart,
        cet1Part,
      ]
        .filter(Boolean)
        .join(" · ");
      return `<g class="bank-scatter-pt" data-comps-open="${esc(p.source_key)}">
        <circle cx="${cx.toFixed(1)}" cy="${cy.toFixed(1)}" r="5" fill="var(--accent)"><title>${esc(tip)}</title></circle>
        ${name}
      </g>`;
    })
    .join("");

  return `
    <div class="fin-chart-card bank-comps-card">
      <div class="fin-chart-head">
        <strong>P / TBV vs. RoTBV Regression (${pts.length} Banks)</strong>
        <span class="doc-sub">X-axis: avg RoTBV (%) · Y-axis: P / TBV (x) · Dashed: OLS fit · Click ticker to open${omittedCount > 0 ? ` · ${omittedCount} omitted (missing avg RoTBV or P/TBV)` : ""}</span>
      </div>
      <svg class="bank-comps-scatter-svg" viewBox="0 0 ${W} ${H}" role="img" aria-label="Bank P/TBV vs RoTBV scatter plot">
        ${gridHtml}
        ${trendHtml}
        ${dotsHtml}
        <text x="${(padL + W - padR) / 2}" y="${H - 3}" text-anchor="middle" fill="var(--ink-3)" font-size="10">Return on Tangible Book Value (RoTBV %)</text>
      </svg>
    </div>
  `;
}

function evidenceLinkHtml(evidence, label = "Source") {
  if (!evidence || typeof evidence !== "object" || !evidence.document_id) return "";
  const locAttr = evidence.locator ? ` data-jump-locator="${esc(evidence.locator)}"` : "";
  const titleAttr = evidence.detail ? ` title="${esc(evidence.detail)}"` : "";
  return `<button type="button" class="result-release" data-jump-doc="${esc(evidence.document_id)}"${locAttr}${titleAttr}>${esc(label)}</button>`;
}

function cet1VerificationLabel(row) {
  if (row?.cet1_scope === "not_applicable") return "N/A";
  const status = row?.cet1_ratio_verification_status;
  const method = row?.cet1_verification_method;
  if (status === "mismatch" || status === "unverified") return status;
  if (method === "arithmetic") return "Reconciled";
  if (method === "filed_xbrl") return "Filed XBRL";
  return status || "unverified";
}

function cet1ScopeLabel(scope) {
  return { regulatory: "regulatory", pro_forma: "pro forma", reported: "reported", not_applicable: "N/A" }[scope] || "";
}

function cet1Source(row) {
  if (row?.cet1_scope === "not_applicable") {
    return row?.cet1_scope_evidence?.detail || "Not applicable";
  }
  const date = row.cet1_ratio_period_end || row.cet1_ratio_period || "Date unavailable";
  const scopeLbl = cet1ScopeLabel(row.cet1_scope);
  const bases = row.cet1_ratios_by_basis || {};
  const labels = { phased_in: "phased in", fully_implemented: "fully implemented" };
  const basis = labels[row.cet1_ratio_basis];
  const other = Object.entries(labels).filter(([key]) => key !== row.cet1_ratio_basis && bases[key] != null)
    .map(([key, label]) => `${Number(bases[key]).toFixed(2)}% ${label}`);
  return [
    date,
    scopeLbl,
    basis,
    ...other,
    row.cet1_ratio_estimated ? "estimated" : "",
    cet1VerificationLabel(row),
  ].filter(Boolean).join(" · ");
}

function ordinaryIncomeDate(row) {
  // Legacy payloads lacked the field altogether. A null date explicitly withholds earnings.
  if ("ordinary_income_period_end" in row) return row.ordinary_income_period_end || "";
  return row.net_income_period_end || row.net_income_period || "";
}

function mdaSource(row) {
  if (row?.cet1_scope === "not_applicable" && row?.cet1_mda_headroom_bps == null) {
    return row?.cet1_scope_evidence?.detail || "Not applicable";
  }
  const evidence = row.cet1_mda_evidence;
  const status = row.cet1_mda_headroom_verification_status || "unverified";
  const methodLbl =
    evidence?.method === "calculated"
      ? "Calculated"
      : evidence?.method === "reported"
        ? "Issuer-reported"
        : evidence
          ? "Issuer-reported"
          : "Calculated";
  const gap = evidence?.at1_gap_bps && evidence.method !== "calculated"
    ? `${evidence.at1_gap_bps} bp AT1 gap`
    : "";
  const detail = evidence?.detail || "";
  return [methodLbl, status, gap, detail].filter(Boolean).join(" · ");
}

export function renderBankCompsPaneHtml({
  data = null,
  loading = false,
  error = null,
  sort = { key: "p_to_tbv", dir: "asc" },
  scope = "all",
  chartWidth = 680,
} = {}) {
  if (loading) {
    return `<div class="dossier-header"><h2>Bank Peer Comps</h2></div><div class="empty-state">Loading bank valuation &amp; KPI peer table…</div>`;
  }
  if (error) {
    return `<div class="dossier-header"><h2>Bank Peer Comps</h2></div><div class="empty-state">${esc(error)}</div>`;
  }
  const allBanks = Array.isArray(data?.banks) ? [...data.banks] : [];
  const followedBanks = allBanks.filter((b) => b.followed !== false);
  const followedCount = followedBanks.length;
  const peerCount = allBanks.length - followedCount;
  const incompleteFollowed = Array.isArray(data?.incomplete_followed)
    ? data.incomplete_followed.map((k) => String(k || "").trim()).filter(Boolean)
    : [];
  const incompletePeers = Array.isArray(data?.incomplete_peers)
    ? data.incomplete_peers.map((k) => String(k || "").trim()).filter(Boolean)
    : [];
  const incompleteAll = Array.isArray(data?.incomplete_keys)
    ? data.incomplete_keys.map((k) => String(k || "").trim()).filter(Boolean)
    : [];
  const onlyFollowed = scope === "followed";
  const hasPeers =
    (peerCount > 0 || incompletePeers.length > 0) &&
    (followedCount > 0 || incompleteFollowed.length > 0 || onlyFollowed);
  const banks = onlyFollowed ? followedBanks : allBanks;
  const medians = onlyFollowed ? data?.medians_followed || {} : data?.medians || {};
  const counts = onlyFollowed ? data?.counts_followed || {} : data?.counts || {};
  const exportHref = onlyFollowed
    ? "/api/banks/comps/export/xlsx?scope=followed"
    : "/api/banks/comps/export/xlsx";
  const incompleteKeys = onlyFollowed ? incompleteFollowed : incompleteAll;
  const scopeToggleHtml = hasPeers
    ? `<div class="comps-scope" role="group" aria-label="Banks shown">
                <button type="button" class="btn btn-sm ${onlyFollowed ? "" : "active"}" aria-pressed="${!onlyFollowed}" data-comps-scope="all">All (${allBanks.length})</button>
                <button type="button" class="btn btn-sm ${onlyFollowed ? "active" : ""}" aria-pressed="${onlyFollowed}" data-comps-scope="followed">Followed (${followedCount})</button>
              </div>`
    : "";
  const incompleteNoticeHtml = incompleteKeys.length
    ? `<div class="xbrl-inline-bar bank-comps-incomplete-warning" role="alert"><div class="doc-sub" style="color:var(--warn, #d97706);">⚠ Incomplete bank coverage: figures unavailable or degraded for ${esc(incompleteKeys.join(", "))}.</div></div>`
    : "";
  if (!banks.length) {
    return `
      <div class="dossier-header">
        <div><h2>Bank Peer Comps</h2></div>
        <div class="dossier-actions">
          ${scopeToggleHtml}
          <a class="btn btn-sm" href="${exportHref}" download="bank-peer-comps.xlsx">Export .xlsx</a>
        </div>
      </div>
      ${incompleteNoticeHtml}
      <div class="empty-state">No bank issuers with financial data in your authorized coverage yet.</div>
    `;
  }

  const sortKey = sort?.key || "p_to_tbv";
  const sortDir = sort?.dir === "desc" ? "desc" : "asc";
  banks.sort((a, b) => {
    const va = a?.[sortKey];
    const vb = b?.[sortKey];
    if (va == null && vb == null) return String(a.ticker || "").localeCompare(String(b.ticker || ""));
    if (va == null) return 1;
    if (vb == null) return -1;
    if (typeof va === "string" || typeof vb === "string") {
      const cmp = String(va).localeCompare(String(vb));
      return sortDir === "desc" ? -cmp : cmp;
    }
    return sortDir === "desc" ? Number(vb) - Number(va) : Number(va) - Number(vb);
  });

  const cols = [
    { key: "ticker", lbl: "Bank", fmt: "bank", tip: "Bank issuer and balance sheet period" },
    { key: "p_to_tbv", lbl: "P/TBV", fmt: "mult", tip: "Price / Tangible Book Value" },
    { key: "rotbv_pct", lbl: "RoTBV", fmt: "pct1", tip: "Return on opening/closing average Tangible Book Value" },
    { key: "pe_ltm", lbl: "P/E", fmt: "pe", tip: "Price / trailing ordinary earnings" },
    { key: "implied_coe_pct", lbl: "Imp. CoE", fmt: "pct1", tip: "Zero-growth, full-payout implied cost of equity (ordinary trailing earnings / market cap)" },
    { key: "total_shareholder_yield_pct", lbl: "Total Yield", fmt: "pct2", tip: "Dividend + buyback yield" },
    { key: "cet1_ratio_pct", lbl: "CET1", fmt: "pct2", tip: "CET1 ratio (date, scope, basis, verification)" },
    { key: "cet1_mda_headroom_bps", lbl: "MDA Hdrm", fmt: "sbps", tip: "CET1 headroom over MDA requirement" },
    { key: "cost_to_income_pct", lbl: "C/I", fmt: "pct1", tip: "Cost / Income ratio" },
    { key: "operating_jaws_pp", lbl: "Jaws", fmt: "pp", tip: "Operating Jaws (OpInc YoY − OpEx YoY)" },
    { key: "cost_of_risk_bps", lbl: "CoR", fmt: "bps", tip: "Cost of Risk (bps)" },
    { key: "npl_ratio_pct", lbl: "NPL", fmt: "pct2", tip: "Non-Performing Loans ratio" },
  ];

  const fmtCell = (val, fmt, row = null, key = "", count = null) => {
    const countSub =
      !row && count != null && Number.isFinite(Number(count))
        ? `<div class="xbrl-sub">n=${Math.round(Number(count))}</div>`
        : "";
    if (row && key === "cet1_ratio_pct" && row.cet1_scope === "not_applicable" && (val == null || !Number.isFinite(Number(val)))) {
      const naReason = row.cet1_scope_evidence?.detail || "Not applicable";
      return `<td class="fin-num">N/A<div class="xbrl-sub bank-comps-reason">${esc(naReason)}</div></td>`;
    }
    if (row && key === "cet1_mda_headroom_bps" && row.cet1_scope === "not_applicable" && (val == null || !Number.isFinite(Number(val)))) {
      return `<td class="fin-num">N/A</td>`;
    }
    if (row && key === "pe_ltm" && val == null && row.pe_ltm_nm) {
      const reason = row.income_warning || "Non-positive earnings";
      return `<td class="fin-num">n/m<div class="xbrl-sub bank-comps-reason">${esc(reason)}</div></td>`;
    }
    if (row && key === "implied_coe_pct" && (val == null || !Number.isFinite(Number(val)))) {
      const disp = row.pe_ltm_nm ? "n/m" : "—";
      const reason = row.income_warning || (row.pe_ltm_nm ? "Non-positive earnings" : "");
      return `<td class="fin-num">${disp}${reason ? `<div class="xbrl-sub bank-comps-reason">${esc(reason)}</div>` : ""}</td>`;
    }
    if (row && key === "rotbv_pct" && (val == null || !Number.isFinite(Number(val)))) {
      const reason = row.return_warning || "";
      return `<td class="fin-num">—${reason ? `<div class="xbrl-sub bank-comps-reason">${esc(reason)}</div>` : ""}</td>`;
    }
    if (row && key === "pe_ltm" && (val == null || !Number.isFinite(Number(val)))) {
      const reason = row.income_warning || "";
      return `<td class="fin-num">—${reason ? `<div class="xbrl-sub bank-comps-reason">${esc(reason)}</div>` : ""}</td>`;
    }
    if (val == null || !Number.isFinite(Number(val))) return `<td class="fin-num">—${countSub}</td>`;
    const n = Number(val);
    if (fmt === "mult") {
      const sub = row?.intangibles_carried_from
        ? `<div class="xbrl-sub">Intang. ${esc(row.intangibles_carried_from)}</div>`
        : countSub;
      return `<td class="fin-num">${n.toFixed(2)}x${sub}</td>`;
    }
    if (fmt === "pe") {
      const incDate = row ? ordinaryIncomeDate(row) : "";
      const tip = row
        ? [incDate ? `Ord. income ${incDate}` : "", row.ordinary_income_evidence?.detail || ""].filter(Boolean).join(" · ")
        : "";
      return `<td class="fin-num"${tip ? ` title="${esc(tip)}"` : ""}>${n.toFixed(1)}x${countSub}</td>`;
    }
    if (fmt === "pct1") {
      if (row && key === "implied_coe_pct") {
        const incDate = ordinaryIncomeDate(row);
        const tip = [
          "Zero-growth, full-payout (ordinary trailing earnings / mkt cap)",
          incDate ? `Ord. income ${incDate}` : "",
          row.ordinary_income_evidence?.detail || "",
        ]
          .filter(Boolean)
          .join(" · ");
        return `<td class="fin-num" title="${esc(tip)}">${n.toFixed(1)}%</td>`;
      }
      if (row && key === "rotbv_pct") {
        const tip =
          row.opening_tbv_date && row.bs_period_end
            ? `Avg TBV ${row.opening_tbv_date}→${row.bs_period_end}`
            : "";
        return `<td class="fin-num"${tip ? ` title="${esc(tip)}"` : ""}>${n.toFixed(1)}%</td>`;
      }
      return `<td class="fin-num">${n.toFixed(1)}%${countSub}</td>`;
    }
    if (key === "cet1_ratio_pct") {
      const sub = row ? `<div class="xbrl-sub">${esc(cet1Source(row))}</div>` : countSub;
      const tip = row
        ? [row.cet1_scope_evidence?.detail || "", row.cet1_estimate_evidence?.detail || ""].filter(Boolean).join(" · ")
        : "";
      return `<td class="fin-num"${tip ? ` title="${esc(tip)}"` : ""}>${n.toFixed(2)}%${sub}</td>`;
    }
    if (fmt === "pct2") return `<td class="fin-num">${n.toFixed(2)}%${countSub}</td>`;
    if (fmt === "bps") return `<td class="fin-num">${Math.round(n)} bps${countSub}</td>`;
    if (fmt === "sbps") {
      const cls = n >= 0 ? " fin-num-pos" : " fin-num-neg";
      const sub = row ? `<div class="xbrl-sub">${esc(mdaSource(row))}</div>` : countSub;
      return `<td class="fin-num${cls}">${n > 0 ? "+" : ""}${Math.round(n)} bps${sub}</td>`;
    }
    if (fmt === "pp") {
      const cls = n > 0 ? " fin-num-pos" : n < 0 ? " fin-num-neg" : "";
      return `<td class="fin-num${cls}">${n > 0 ? "+" : ""}${n.toFixed(1)} pp${countSub}</td>`;
    }
    return `<td class="fin-num">${esc(String(val))}${countSub}</td>`;
  };

  const thead = cols
    .map((c) => {
      const arrow = sortKey === c.key ? (sortDir === "desc" ? " ↓" : " ↑") : "";
      const tipAttr = c.tip ? ` title="${esc(c.tip)}"` : "";
      return `<th${tipAttr}><button type="button" class="fin-sort-btn" data-comps-sort="${esc(c.key)}">${esc(c.lbl)}${arrow}</button></th>`;
    })
    .join("");

  const tbody = banks
    .map((b) => {
      const warnCnt = Number(b.warn_count || 0);
      const warnMsgs = Array.isArray(b.warn_messages) ? b.warn_messages : [];
      const warnTitle = warnMsgs.length ? warnMsgs.join("\n") : `${warnCnt} statement check warning(s)`;
      const warnBadge =
        warnCnt > 0
          ? ` <span class="badge warn bank-comps-warn-badge" title="${esc(warnTitle)}">⚠ ${warnCnt}</span>`
          : "";
      const incDateEnd = ordinaryIncomeDate(b);
      const dateNote =
        incDateEnd && b.bs_period_end && incDateEnd !== b.bs_period_end
          ? `<div class="xbrl-sub">Book ${esc(b.bs_period_end)} · Ord. inc. ${esc(incDateEnd)}</div>`
          : "";
      return `
      <tr>
        <td>
          <button type="button" class="xbrl-link" data-comps-open="${esc(b.source_key)}">
            <strong>${esc(b.ticker || b.source_key)}</strong>
          </button>${warnBadge}${
            b.outdated
              ? ` <span class="badge warn" title="The balance sheet is over 500 days old. Book multiples and equity returns are withheld.">Old figures</span>`
              : ""
          }
          <div class="xbrl-sub">${esc(b.name)}${b.bs_period ? ` · ${esc(b.bs_period)}` : ""}</div>
          ${dateNote}
        </td>
        ${cols.slice(1).map((c) => fmtCell(b[c.key], c.fmt, b, c.key)).join("")}
      </tr>
    `;
    })
    .join("");

  const medianRow = `
    <tr class="bank-comps-median-row">
      <td><strong>Median (${banks.length})</strong></td>
      ${cols.slice(1).map((c) => fmtCell(medians[c.key], c.fmt, null, c.key, counts[c.key])).join("")}
    </tr>
  `;

  return `
    <div class="dossier-header">
      <div>
        <h2>Bank Peer Comps</h2>
        <div class="doc-sub">${banks.length} banks · Imp. CoE: zero-growth, full-payout (ordinary earnings / mkt cap) · RoTBV: opening/closing avg TBV · Click headers to sort</div>
      </div>
      <div class="dossier-actions">
        ${scopeToggleHtml}
        <a class="btn btn-sm" href="${exportHref}" download="bank-peer-comps.xlsx">Export .xlsx</a>
      </div>
    </div>
    ${incompleteNoticeHtml}
    ${renderBankCompsScatterSvg(banks, chartWidth)}
    <div class="table-card">
      <div class="table-scroll">
        <table class="fin-table bank-comps-table">
          <thead><tr>${thead}</tr></thead>
          <tbody>${tbody}${medianRow}</tbody>
        </table>
      </div>
    </div>
  `;
}

function renderDocumentRow(d, { showCompany = false, companyMap = null } = {}) {
  const isWebcast = d.form_family === "webcast";
  const safeExternalUrl = isWebcast && isSafeHttpsUrl(d.source_url) ? d.source_url : "";
  const rowAttr = isWebcast
    ? safeExternalUrl
      ? `data-open-external="${esc(safeExternalUrl)}"`
      : `data-webcast-unavailable="1"`
    : `data-open-doc="${esc(d.document_id)}"`;
  const extMark = isWebcast && safeExternalUrl ? ` <span class="ext-indicator" aria-label="Opens in new tab">↗</span>` : "";
  const comp = showCompany && companyMap ? companyMap.get(d.source_key) : null;
  const companyCell = showCompany
    ? `<td><div class="latest-comp-ticker">${esc(comp?.ticker || d.source_key)}</div><div class="latest-comp-name">${esc(comp?.name || "")}</div></td>`
    : "";
  return `
    <tr ${rowAttr}>
      ${companyCell}
      <td><span class="badge badge-blue">${esc(d.display_form_type || d.form_type)}</span></td>
      <td class="mono">${esc(d.filing_date)}</td>
      <td class="mono">${esc(d.period_end || "—")}</td>
      <td>${esc(d.title || d.form_type)}${extMark}</td>
      <td><span class="badge badge-muted">${esc(formatAdapterLabel(d.adapter))}</span></td>
    </tr>
  `;
}

function renderLatestFeedPane() {
  const pills = buildFamilyPills(state.latestDocs);
  const visibleDocs = state.familyFilter
    ? state.latestDocs.filter((d) => (d.form_family || "other") === state.familyFilter)
    : state.latestDocs;
  const companyMap = new Map(state.companies.map((c) => [c.source_key, c]));

  return `
    <div class="matrix-head">
      <div>
        <h1 class="matrix-title">Latest Filings <span class="badge badge-muted">All companies</span></h1>
        <div class="doc-sub">Newest disclosures across ${state.companies.length} covered companies (webcasts excluded)</div>
      </div>
    </div>
    ${
      state.latestLoading
        ? `<div class="empty-state">Loading latest filings…</div>`
        : `
      <div class="filter-pills">
        ${pills
          .map(
            (p) =>
              `<button type="button" class="pill ${state.familyFilter === p.key ? "active" : ""}" data-family="${esc(p.key)}">${esc(p.label)} (${p.count})</button>`
          )
          .join("")}
      </div>
      ${
        visibleDocs.length
          ? `
        <div class="filing-table-wrap">
          <table class="filing-table">
            <thead>
              <tr><th>Company</th><th>Form</th><th>Filed</th><th>Period</th><th>Title</th><th>Source</th></tr>
            </thead>
            <tbody>
              ${visibleDocs.map((d) => renderDocumentRow(d, { showCompany: true, companyMap })).join("")}
            </tbody>
          </table>
        </div>
      `
          : `<div class="empty-state">No filings match this filter yet.</div>`
      }
    `
    }
  `;
}

export function normalizeFactsPeriodicity(raw) {
  const norm = String(raw || "").trim().toLowerCase();
  if (norm === "quarterly") return "quarterly";
  if (norm === "combined") return "combined";
  return "annual";
}

export function companyFactsRequestUrl(sourceKey, periodicity = "annual") {
  const norm = normalizeFactsPeriodicity(periodicity);
  return `/api/companies/${encodeURIComponent(sourceKey)}/facts?periodicity=${encodeURIComponent(norm)}`;
}

export function sliceFinancialPeriods(
  periods,
  periodMeta = {},
  { order = "asc", range = "4y", isQuarterly = false } = {}
) {
  const sorted = sortFinancialPeriods(periods, periodMeta, order);
  if (!isQuarterly || range === "all") return sorted;
  const limit = range === "2y" ? 8 : 16;
  if (sorted.length <= limit) return sorted;
  return order === "desc" ? sorted.slice(0, limit) : sorted.slice(-limit);
}

export function buildFinancialTableThead(
  periods,
  periodMeta = {},
  { labelTitle = "Line Item", order = "asc", warnByPeriod = {}, showTieout = false } = {}
) {
  const parsed = periods.map((p) => {
    const m = /^(\d{4})-(Q[1-4]|H[12])(.*)$/i.exec(String(p || "").trim());
    return m
      ? { raw: p, year: m[1], sub: `${m[2].toUpperCase()}${m[3] || ""}` }
      : { raw: p, year: "", sub: String(p || "") };
  });
  const groupedCount = parsed.filter((x) => x.year).length;
  const useTwoTier = groupedCount >= 2;
  const latestIdx = periods.length ? (order === "desc" ? 0 : periods.length - 1) : -1;

  const colClasses = parsed.map((item, i) => {
    const cls = [];
    if (useTwoTier && i > 0 && item.year && item.year !== parsed[i - 1].year) {
      cls.push("fin-fy-start");
    }
    if (i === latestIdx && periods.length > 1) {
      cls.push("fin-col-latest");
    }
    return cls.join(" ");
  });

  if (!useTwoTier) {
    const headerCells = periods
      .map((p, i) => {
        const meta = periodMeta[p] || {};
        const pe = meta.period_end || "";
        const tie = showTieout ? meta.tie_out : null;
        const warnList = warnByPeriod[p] || [];
        const badge =
          tie === "pass"
            ? ` <span class="fin-tieout-pass" title="All calculation subtotals reconcile">✓</span>`
            : tie === "warn"
              ? ` <span class="fin-tieout-warn" title="${esc(warnList.join("; ") || "Subtotal check warning")}">⚠</span>`
              : "";
        const clsAttr = colClasses[i] ? ` class="${colClasses[i]}"` : "";
        return `<th${clsAttr} data-export-label="${esc(p)}">${esc(p)}${badge}${pe ? `<div class="xbrl-sub">${esc(pe)}</div>` : ""}</th>`;
      })
      .join("");
    return {
      theadHtml: `<thead><tr><th>${esc(labelTitle)}</th>${headerCells}</tr></thead>`,
      colClasses,
    };
  }

  // Group contiguous columns sharing the same fiscal year
  const runs = [];
  for (let i = 0; i < parsed.length; i += 1) {
    const item = parsed[i];
    const prev = runs[runs.length - 1];
    if (prev && prev.year === item.year) {
      prev.count += 1;
      prev.subs.push(item.sub);
    } else {
      runs.push({ year: item.year, count: 1, subs: [item.sub], startIdx: i });
    }
  }
  const newestYear = parsed.reduce((mx, x) => (x.year && x.year > mx ? x.year : mx), "");
  const yearCells = runs
    .map((run, idx) => {
      const isYtd =
        Boolean(run.year) &&
        run.year === newestYear &&
        run.count < 4 &&
        !run.subs.some((s) => s.startsWith("Q4") || s.startsWith("H2"));
      const cls = ["fin-year-group", idx > 0 && run.year ? "fin-fy-start" : ""]
        .filter(Boolean)
        .join(" ");
      return `<th colspan="${run.count}" class="${cls}">${esc(run.year || "—")}${isYtd ? ' <span class="fin-ytd-tag">YTD</span>' : ""}</th>`;
    })
    .join("");

  const subCells = parsed
    .map((item, i) => {
      const p = item.raw;
      const meta = periodMeta[p] || {};
      const pe = meta.period_end || "";
      const tie = showTieout ? meta.tie_out : null;
      const warnList = warnByPeriod[p] || [];
      const badge =
        tie === "pass"
          ? ` <span class="fin-tieout-pass" title="All calculation subtotals reconcile">✓</span>`
          : tie === "warn"
            ? ` <span class="fin-tieout-warn" title="${esc(warnList.join("; ") || "Subtotal check warning")}">⚠</span>`
            : "";
      const tip = `${p}${pe ? ` · ${pe}` : ""}`;
      const clsAttr = colClasses[i] ? ` class="${colClasses[i]}"` : "";
      return `<th${clsAttr} data-export-label="${esc(p)}" title="${esc(tip)}">${esc(item.sub)}${badge}</th>`;
    })
    .join("");

  return {
    theadHtml: `<thead><tr class="fin-year-group-row" data-export-skip="1"><th rowspan="2" class="fin-col-label">${esc(labelTitle)}</th>${yearCells}</tr><tr class="fin-subperiod-row">${subCells}</tr></thead>`,
    colClasses,
  };
}

const PERIOD_SUB_ORDINAL = { Q1: 1, Q2: 2, H1: 2, Q3: 3, Q4: 4, H2: 4, FY: 5 };

export function sortFinancialPeriods(periods, periodMeta = {}, order = "asc") {
  const list = Array.isArray(periods) ? [...periods] : [];
  const parseRank = (p) => {
    const s = String(p || "").trim();
    if (s.toUpperCase() === "LTM") return [999999, 99, "9999-99-99"];
    const fy = /^FY(\d{4})$/i.exec(s);
    if (fy) return [Number(fy[1]), PERIOD_SUB_ORDINAL.FY, String(periodMeta?.[s]?.period_end || "")];
    const sub = /^(\d{4})-(Q[1-4]|H[12])$/i.exec(s);
    if (sub) {
      return [
        Number(sub[1]),
        PERIOD_SUB_ORDINAL[sub[2].toUpperCase()] || 0,
        String(periodMeta?.[s]?.period_end || ""),
      ];
    }
    const pe = String(periodMeta?.[s]?.period_end || "");
    const ym = /^(\d{4})/.exec(pe);
    return [ym ? Number(ym[1]) : 0, 0, pe || s];
  };
  list.sort((a, b) => {
    const ra = parseRank(a);
    const rb = parseRank(b);
    let cmp = ra[0] - rb[0];
    if (cmp === 0) cmp = ra[1] - rb[1];
    if (cmp === 0) cmp = ra[2].localeCompare(rb[2]);
    return order === "desc" ? -cmp : cmp;
  });
  return list;
}

const STATEMENT_SECTION_LABELS = {
  pnl: "P&L",
  bs: "Balance Sheet",
  cf: "Cash Flow",
  capital: "Capital & Asset Quality",
  kpi: "KPIs",
};

function formatAccountingNumber(val, { scaleLabel = "", isPerShare = false, isShares = false, unit = "" } = {}) {
  if (val == null || !Number.isFinite(Number(val))) return "—";
  const num = Number(val);
  if (isPerShare) {
    const abs = Math.abs(num).toLocaleString(undefined, {
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
    });
    const prefix = unit.toUpperCase().startsWith("USD") ? "$" : unit.toUpperCase().startsWith("EUR") ? "€" : unit.toUpperCase().startsWith("GBP") ? "£" : "";
    return num < 0 ? `(${prefix}${abs})` : `${prefix}${abs}`;
  }
  const lowerScale = String(scaleLabel || "").toLowerCase();
  const divisor = isShares
    ? Math.abs(num) >= 1e6
      ? 1e6
      : 1
    : lowerScale.includes("million")
      ? 1e6
      : lowerScale.includes("thousand")
        ? 1e3
        : 1;
  const scaled = num / divisor;
  const absFormatted = Math.abs(scaled).toLocaleString(undefined, {
    maximumFractionDigits: Math.abs(scaled) < 10 ? 1 : 0,
  });
  return scaled < 0 ? `(${absFormatted})` : absFormatted;
}

const FIN_CHART_COLORS = ["#60a5fa", "#34d399", "#f59e0b", "#c084fc"];

function formatCompactMoney(val, currency) {
  if (val == null || !Number.isFinite(Number(val))) return "—";
  const num = Number(val);
  const abs = Math.abs(num);
  const prefix = currencyPrefix(currency);
  const sign = num < 0 ? "-" : "";
  if (abs >= 1e12) return `${sign}${prefix}${(abs / 1e12).toFixed(2)}T`;
  if (abs >= 1e9) return `${sign}${prefix}${(abs / 1e9).toFixed(1)}B`;
  if (abs >= 1e6) return `${sign}${prefix}${(abs / 1e6).toFixed(0)}M`;
  if (abs >= 1e3) return `${sign}${prefix}${(abs / 1e3).toFixed(1)}K`;
  return `${sign}${prefix}${abs.toFixed(1)}`;
}

export function renderFinancialsChartSvg(rows, periods, selectedKeys, { scaleLabel = "" } = {}) {
  const keys = Array.isArray(selectedKeys) ? selectedKeys.filter(Boolean).slice(0, 4) : [];
  if (!keys.length || !Array.isArray(rows) || !Array.isArray(periods) || !periods.length) return "";
  const rowMap = new Map();
  for (const r of rows) {
    const k = String(r.key || r.concept || r.label || "");
    if (k && !rowMap.has(k)) rowMap.set(k, r);
  }
  const activeSeries = keys
    .map((k, idx) => ({ key: k, row: rowMap.get(k), color: FIN_CHART_COLORS[idx % FIN_CHART_COLORS.length] }))
    .filter((s) => s.row && !s.row.is_abstract);
  if (!activeSeries.length) return "";

  // Chronological order left-to-right for chart readability
  const chartPeriods = [...periods];
  if (chartPeriods.length >= 2) {
    const first = chartPeriods[0];
    const last = chartPeriods[chartPeriods.length - 1];
    if (first === "LTM" || (String(first) > String(last) && last !== "LTM")) {
      chartPeriods.reverse();
    }
  }

  const allVals = [];
  for (const s of activeSeries) {
    for (const p of chartPeriods) {
      const v = s.row.values?.[p]?.val;
      if (v != null && Number.isFinite(Number(v))) allVals.push(Number(v));
    }
  }
  if (!allVals.length) return "";

  const minV = Math.min(0, ...allVals);
  const maxV = Math.max(0, ...allVals);
  const span = maxV > minV ? maxV - minV : Math.max(1, Math.abs(maxV) * 0.1 || 1);
  const lo = minV < 0 ? minV - span * 0.08 : 0;
  const hi = maxV + span * 0.1;

  const W = 760;
  const H = 170;
  const padL = 62;
  const padR = 16;
  const padT = 14;
  const padB = 26;
  const plotW = W - padL - padR;
  const plotH = H - padT - padB;
  const yFor = (v) => padT + ((hi - v) / (hi - lo)) * plotH;
  const zeroY = yFor(0);

  const nP = chartPeriods.length;
  const slotW = plotW / Math.max(1, nP);
  const isSingle = activeSeries.length === 1;
  const firstFmt = activeSeries[0].row.format || "";
  const firstUnit = activeSeries[0].row.unit || "";

  const fmtAxis = (v) => {
    if (firstUnit === "ratio") return `${(v * 100).toFixed(2)}%`;
    if (firstFmt === "pct" || firstUnit === "%") return `${v.toFixed(0)}%`;
    if (firstFmt === "multiple" || firstUnit === "x") return `${v.toFixed(1)}x`;
    return formatCompactMoney(v, firstUnit);
  };

  let shapes = "";
  if (isSingle) {
    const s = activeSeries[0];
    const barW = Math.min(44, Math.max(10, slotW * 0.56));
    shapes = chartPeriods
      .map((p, i) => {
        const raw = s.row.values?.[p]?.val;
        if (raw == null || !Number.isFinite(Number(raw))) return "";
        const v = Number(raw);
        const x = padL + i * slotW + (slotW - barW) / 2;
        const y = v >= 0 ? yFor(v) : zeroY;
        const h = Math.max(2, Math.abs(yFor(v) - zeroY));
        const tip = `${s.row.label} · ${p}: ${fmtAxis(v)}`;
        return `<rect x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="${barW.toFixed(1)}" height="${h.toFixed(1)}" rx="3" fill="${s.color}" opacity="0.88"><title>${esc(tip)}</title></rect>`;
      })
      .join("");
  } else {
    shapes = activeSeries
      .map((s) => {
        const pts = [];
        const dots = [];
        chartPeriods.forEach((p, i) => {
          const raw = s.row.values?.[p]?.val;
          if (raw == null || !Number.isFinite(Number(raw))) return;
          const v = Number(raw);
          const cx = padL + i * slotW + slotW / 2;
          const cy = yFor(v);
          pts.push(`${cx.toFixed(1)},${cy.toFixed(1)}`);
          dots.push(
            `<circle cx="${cx.toFixed(1)}" cy="${cy.toFixed(1)}" r="3.5" fill="${s.color}"><title>${esc(`${s.row.label} · ${p}: ${fmtAxis(v)}`)}</title></circle>`
          );
        });
        const line =
          pts.length >= 2
            ? `<polyline fill="none" stroke="${s.color}" stroke-width="2" points="${pts.join(" ")}" />`
            : "";
        return `${line}${dots.join("")}`;
      })
      .join("");
  }

  const labelStep = nP > 10 ? Math.ceil(nP / 8) : 1;
  const xLabels = chartPeriods
    .map((p, i) => {
      const isLast = i === nP - 1;
      const isStep = i % labelStep === 0;
      const tooCloseToLast = !isLast && nP - 1 - i < Math.ceil(labelStep / 2);
      if (labelStep > 1 && !isLast && (!isStep || tooCloseToLast)) return "";
      const cx = padL + i * slotW + slotW / 2;
      return `<text x="${cx.toFixed(1)}" y="${H - 8}" text-anchor="middle" fill="var(--ink-3)" font-size="10">${esc(p)}</text>`;
    })
    .join("");

  const legendHtml = activeSeries
    .map(
      (s) => `
      <span class="fin-legend-chip">
        <span class="fin-legend-dot" style="background:${s.color}"></span>
        <span>${esc(s.row.label)}</span>
        <button type="button" class="fin-legend-rm" data-chart-remove="${esc(s.key)}" aria-label="Remove ${esc(s.row.label)}">×</button>
      </span>
    `
    )
    .join("");

  return `
    <div class="fin-chart-card">
      <div class="fin-chart-head">
        <div class="fin-chart-legend">${legendHtml}</div>
        <button type="button" class="btn btn-xs" id="fin-chart-clear">Clear chart</button>
      </div>
      <svg class="fin-chart-svg" viewBox="0 0 ${W} ${H}" role="img" aria-label="Financial series chart${scaleLabel ? ` (${esc(scaleLabel)})` : ""}">
        <line x1="${padL}" y1="${padT}" x2="${W - padR}" y2="${padT}" stroke="var(--rule)" stroke-dasharray="2,3" />
        <line x1="${padL}" y1="${zeroY.toFixed(1)}" x2="${W - padR}" y2="${zeroY.toFixed(1)}" stroke="var(--rule)" />
        <text x="${padL - 6}" y="${padT + 4}" text-anchor="end" fill="var(--ink-3)" font-size="10">${esc(fmtAxis(hi))}</text>
        <text x="${padL - 6}" y="${zeroY.toFixed(1)}" text-anchor="end" fill="var(--ink-3)" font-size="10">${esc(fmtAxis(0))}</text>
        ${shapes}
        ${xLabels}
      </svg>
    </div>
  `;
}

export function renderValuationChipsHtml(valuation) {
  if (!valuation) return "";
  const ccy = valuation.currency || "";
  if (valuation.template === "bank") {
    const chips = [];
    if (valuation.p_to_tbv != null) {
      chips.push(
        `<span class="mkt-chip" title="${esc(`Market Cap ${formatCompactMoney(valuation.market_cap, ccy)} / TBV ${formatCompactMoney(valuation.tangible_book_value, ccy)} (${valuation.bs_period || ""})`)}"><em>P/TBV</em> <strong>${esc(Number(valuation.p_to_tbv).toFixed(2))}x</strong></span>`
      );
    }
    if (valuation.p_to_bv != null) {
      chips.push(
        `<span class="mkt-chip" title="${esc(`Market Cap ${formatCompactMoney(valuation.market_cap, ccy)} / Book Value ${formatCompactMoney(valuation.book_value, ccy)} (${valuation.bs_period || ""})`)}"><em>P/BV</em> <strong>${esc(Number(valuation.p_to_bv).toFixed(2))}x</strong></span>`
      );
    }
    if (valuation.tangible_book_value != null) {
      chips.push(
        `<span class="mkt-chip" title="${esc(`Book Value ${formatCompactMoney(valuation.book_value, ccy)} - Intangibles ${formatCompactMoney(valuation.intangibles || 0, ccy)} (${valuation.bs_period || ""})`)}"><em>TBV</em> <strong>${esc(formatCompactMoney(valuation.tangible_book_value, ccy))}</strong></span>`
      );
    }
    if (valuation.total_shareholder_yield_pct != null) {
      const hasDiv = valuation.dividend_yield_pct != null && Number(valuation.dividend_yield_pct) > 0;
      const hasBb = valuation.buyback_yield_pct != null && Number(valuation.buyback_yield_pct) > 0;
      const lbl = hasDiv && hasBb ? "Total Yield" : hasBb ? "Buyback Yield" : "Div Yield";
      const parts = [
        valuation.dividend_yield_pct != null ? `Div ${Number(valuation.dividend_yield_pct).toFixed(2)}% (${valuation.dividend_yield_source || "market"})` : null,
        valuation.buyback_yield_pct != null ? `Buyback ${Number(valuation.buyback_yield_pct).toFixed(2)}% (${valuation.buyback_label || "auth."})` : null,
      ].filter(Boolean);
      chips.push(
        `<span class="mkt-chip" title="${esc(parts.join(" + "))}"><em>${lbl}</em> <strong>${esc(Number(valuation.total_shareholder_yield_pct).toFixed(2))}%</strong></span>`
      );
    }
    return chips.join("");
  }
  if (valuation.template !== "corporate") return "";
  const chips = [];
  if (valuation.enterprise_value != null) {
    const bridgeParts = [
      valuation.market_cap != null ? `Mkt Cap ${formatCompactMoney(valuation.market_cap, ccy)}` : null,
      valuation.total_debt != null ? `+ Debt ${formatCompactMoney(valuation.total_debt, ccy)}` : null,
      valuation.minority_interest ? `+ NCI ${formatCompactMoney(valuation.minority_interest, ccy)}` : null,
      valuation.preferred_stock ? `+ Pref ${formatCompactMoney(valuation.preferred_stock, ccy)}` : null,
      valuation.cash_and_st_investments != null ? `- Cash & ST Inv ${formatCompactMoney(valuation.cash_and_st_investments, ccy)}` : null,
    ].filter(Boolean);
    if (valuation.fx_rate && valuation.fx_rate !== 1) {
      bridgeParts.push(`(FX ${valuation.market_currency}→${ccy} @ ${valuation.fx_rate})`);
    }
    if (valuation.operating_lease_liabilities) {
      bridgeParts.push(`Memo: Op Leases ${formatCompactMoney(valuation.operating_lease_liabilities, ccy)} excl.`);
    }
    chips.push(
      `<span class="mkt-chip" title="${esc(`EV = ${bridgeParts.join(" ")} · BS ${valuation.bs_period || ""}`)}"><em>EV</em> <strong>${esc(formatCompactMoney(valuation.enterprise_value, ccy))}</strong></span>`
    );
  }
  if (valuation.net_debt != null) {
    const isNetCash = Number(valuation.net_debt) < 0;
    const lbl = isNetCash ? "Net Cash" : "Net Debt";
    const dispVal = isNetCash ? Math.abs(Number(valuation.net_debt)) : Number(valuation.net_debt);
    chips.push(
      `<span class="mkt-chip" title="${esc(`Total Debt ${formatCompactMoney(valuation.total_debt, ccy)} - Cash & ST Inv ${formatCompactMoney(valuation.cash_and_st_investments, ccy)} (${valuation.bs_period || ""})`)}"><em>${lbl}</em> <strong>${esc(formatCompactMoney(dispVal, ccy))}</strong></span>`
    );
  }
  if (valuation.ebitda != null) {
    const pLbl = valuation.flow_is_ltm ? "LTM EBITDA" : `${valuation.flow_period || "FY"} EBITDA`;
    chips.push(
      `<span class="mkt-chip" title="${esc(`${valuation.flow_period || ""} Operating Income + D&A`)}"><em>${esc(pLbl)}</em> <strong>${esc(formatCompactMoney(valuation.ebitda, ccy))}</strong></span>`
    );
  }
  if (valuation.ev_to_ebitda != null) {
    chips.push(
      `<span class="mkt-chip" title="${esc(`Enterprise Value / ${valuation.flow_period || "LTM"} EBITDA`)}"><em>EV/EBITDA</em> <strong>${esc(Number(valuation.ev_to_ebitda).toFixed(1))}x</strong></span>`
    );
  }
  return chips.join("");
}

export function renderRatiosValuationPaneHtml(
  factsData,
  valuation,
  { order = "asc", chartKeys = [] } = {}
) {
  const isCorp = factsData?.template !== "bank";
  const rawPeriods = Array.isArray(factsData?.ratios_periods) ? factsData.ratios_periods : [];
  const periods = sortFinancialPeriods(rawPeriods, factsData?.period_meta, order);
  const ratios = Array.isArray(factsData?.ratios) ? factsData.ratios : [];
  const ltmMeta = factsData?.ltm_meta || null;
  const ccy = valuation?.currency || "";

  let valCardHtml = "";
  if (!isCorp && valuation && valuation.template === "bank") {
    const ordIncDate = ordinaryIncomeDate(valuation);
    const ordIncLink = evidenceLinkHtml(valuation.ordinary_income_evidence, "Source");
    const cet1Links = [
      evidenceLinkHtml(valuation.cet1_scope_evidence, "Scope"),
      evidenceLinkHtml(valuation.cet1_estimate_evidence, "Est."),
      evidenceLinkHtml(valuation.cet1_mda_evidence, "MDA"),
    ]
      .filter(Boolean)
      .join(" ");
    const tiles = [
      valuation.p_to_tbv != null
        ? {
            k: "P / TBV",
            v: `${Number(valuation.p_to_tbv).toFixed(2)}x`,
            sub: [
              `BS ${valuation.bs_period_end || valuation.bs_period || ""}`,
              valuation.intangibles_carried_from ? `intangibles ${valuation.intangibles_carried_from}` : "",
            ]
              .filter(Boolean)
              .join(" · "),
          }
        : null,
      valuation.p_to_bv != null
        ? { k: "P / BV", v: `${Number(valuation.p_to_bv).toFixed(2)}x`, sub: `Ordinary equity` }
        : null,
      valuation.tangible_book_value != null
        ? {
            k: "Tangible Book Value",
            v: formatCompactMoney(valuation.tangible_book_value, ccy),
            sub: valuation.tbv_per_share != null ? `${formatCompactMoney(valuation.tbv_per_share, ccy)} / sh` : `BV less intangibles`,
          }
        : null,
      valuation.rotbv_pct != null || valuation.return_warning
        ? {
            k: "RoTBV",
            v: valuation.rotbv_pct != null ? `${Number(valuation.rotbv_pct).toFixed(1)}%` : "—",
            sub:
              valuation.rotbv_pct != null
                ? [
                    ordIncDate || "Annual",
                    valuation.opening_tbv_date && valuation.bs_period_end
                      ? `avg TBV ${valuation.opening_tbv_date}→${valuation.bs_period_end}`
                      : valuation.rotbv_basis === "avg"
                        ? "avg TBV"
                        : "eop TBV",
                    valuation.return_warning || "",
                  ]
                    .filter(Boolean)
                    .join(" · ")
                : valuation.return_warning,
          }
        : null,
      valuation.pe_ltm != null || valuation.pe_ltm_nm || valuation.income_warning
        ? {
            k: "P / E",
            v:
              valuation.pe_ltm != null
                ? `${Number(valuation.pe_ltm).toFixed(1)}x`
                : valuation.pe_ltm_nm
                  ? "n/m"
                  : "—",
            subHtml: `${esc(
              [
                ordIncDate || "LTM",
                valuation.ordinary_income_evidence?.detail || "",
                valuation.income_warning || (valuation.pe_ltm_nm ? "Non-positive ordinary earnings" : ""),
              ]
                .filter(Boolean)
                .join(" · ")
            )}${ordIncLink ? ` ${ordIncLink}` : ""}`,
          }
        : null,
      valuation.implied_coe_pct != null || valuation.pe_ltm_nm || valuation.income_warning
        ? {
            k: "Implied CoE",
            v:
              valuation.implied_coe_pct != null
                ? `${Number(valuation.implied_coe_pct).toFixed(1)}%`
                : valuation.pe_ltm_nm
                  ? "n/m"
                  : "—",
            subHtml: `${esc(
              valuation.implied_coe_pct != null
                ? [
                    "Zero-growth, full payout · ordinary earnings / mkt cap",
                    ordIncDate ? `Ord. income ${ordIncDate}` : "",
                    valuation.ordinary_income_evidence?.detail || "",
                  ]
                    .filter(Boolean)
                    .join(" · ")
                : [
                    "Zero-growth, full payout",
                    valuation.income_warning || (valuation.pe_ltm_nm ? "Non-positive ordinary earnings" : ""),
                  ]
                    .filter(Boolean)
                    .join(" · ")
            )}${ordIncLink ? ` ${ordIncLink}` : ""}`,
          }
        : null,
      valuation.dividend_yield_pct != null
        ? { k: "Dividend Yield", v: `${Number(valuation.dividend_yield_pct).toFixed(2)}%`, sub: valuation.dividend_yield_source === "filings" ? "TTM (filings)" : "TTM (market)" }
        : null,
      valuation.buyback_yield_pct != null
        ? { k: "Buyback Yield", v: `${Number(valuation.buyback_yield_pct).toFixed(2)}%`, sub: valuation.buyback_label || "Active auth." }
        : null,
      valuation.total_shareholder_yield_pct != null && valuation.buyback_yield_pct != null
        ? { k: "Total Shareholder Yield", v: `${Number(valuation.total_shareholder_yield_pct).toFixed(2)}%`, sub: "Dividend + Buyback" }
        : null,
      valuation.cet1_ratio_pct != null || valuation.cet1_scope === "not_applicable"
        ? valuation.cet1_scope === "not_applicable" && valuation.cet1_ratio_pct == null
          ? {
              k: "CET1 Ratio",
              v: "N/A",
              subHtml: `${esc(valuation.cet1_scope_evidence?.detail || "Not applicable")}${cet1Links ? ` ${cet1Links}` : ""}`,
            }
          : {
              k: "CET1 Ratio",
              v: `${Number(valuation.cet1_ratio_pct).toFixed(2)}%`,
              subHtml: `${esc(
                valuation.cet1_mda_headroom_bps != null
                  ? `${cet1Source(valuation)} · ${valuation.cet1_mda_headroom_bps >= 0 ? "+" : ""}${Math.round(valuation.cet1_mda_headroom_bps)} bps vs MDA (${mdaSource(valuation)})`
                  : `${cet1Source(valuation)} · No matching MDA threshold`
              )}${cet1Links ? ` ${cet1Links}` : ""}`,
            }
        : null,
      valuation.npl_ratio_pct != null
        ? {
            k: "NPL / NPE Ratio",
            v: `${Number(valuation.npl_ratio_pct).toFixed(2)}%`,
            sub:
              valuation.npl_coverage_pct != null
                ? `Coverage ${Number(valuation.npl_coverage_pct).toFixed(1)}%`
                : "Gross",
          }
        : null,
      valuation.cost_of_risk_bps != null
        ? {
            k: "Cost of Risk",
            v: `${Math.round(valuation.cost_of_risk_bps)} bps`,
            sub: "Annualised",
          }
        : null,
    ].filter(Boolean);

    const bridgeRows = [
      valuation.total_equity != null
        ? { lbl: "Total Equity (IFRS)", val: formatCompactMoney(valuation.total_equity, ccy), cls: "" }
        : null,
      valuation.nci
        ? { lbl: "Less: Non-Controlling Interests (NCI)", val: `(${formatCompactMoney(valuation.nci, ccy)})`, cls: "" }
        : null,
      valuation.at1_equity
        ? { lbl: "Less: AT1 / Other Equity Instruments", val: `(${formatCompactMoney(valuation.at1_equity, ccy)})`, cls: "" }
        : null,
      valuation.book_value != null
        ? { lbl: "Book Value (Ordinary Shareholders' Equity)", val: formatCompactMoney(valuation.book_value, ccy), cls: "fin-bridge-subtotal" }
        : null,
      valuation.intangibles != null
        ? { lbl: "Less: Goodwill & Other Intangible Assets", val: valuation.intangibles > 0 ? `(${formatCompactMoney(valuation.intangibles, ccy)})` : formatCompactMoney(0, ccy), cls: "" }
        : null,
      valuation.tangible_book_value != null
        ? { lbl: "Tangible Book Value (TBV)", val: formatCompactMoney(valuation.tangible_book_value, ccy), cls: "fin-bridge-subtotal" }
        : null,
      valuation.foreseeable_distributions != null && valuation.foreseeable_distributions > 0
        ? { lbl: "Less: Foreseeable Distributions (Dividends & Buybacks)", val: `(${formatCompactMoney(valuation.foreseeable_distributions, ccy)})`, cls: "" }
        : null,
      valuation.tangible_book_value_ex_distributions != null
        ? { lbl: "TBV ex Foreseeable Distributions", val: formatCompactMoney(valuation.tangible_book_value_ex_distributions, ccy), cls: "fin-bridge-subtotal" }
        : null,
      valuation.cet1_capital != null
        ? { lbl: valuation.foreseeable_distributions != null ? "± Net Regulatory Adjustments" : "± Net Regulatory Adjustments & Foreseeable Distributions", val: valuation.net_regulatory_adjustments != null ? formatCompactMoney(valuation.net_regulatory_adjustments, ccy) : "—", cls: "" }
        : valuation.latest_cet1_capital != null
          ? { lbl: `CET1 Capital (${valuation.latest_cet1_period || "Latest"}; BS is ${valuation.bs_period || "earlier"})`, val: formatCompactMoney(valuation.latest_cet1_capital, ccy), cls: "fin-bridge-muted" }
          : valuation.cet1_scope === "not_applicable"
            ? { lbl: "CET1 Capital (Regulatory)", val: "N/A", cls: "fin-bridge-muted" }
            : { lbl: "± Regulatory Adjustments & Foreseeable Distributions → CET1", val: "Pending Pillar 3 / Capital note", cls: "fin-bridge-muted" },
      valuation.cet1_capital != null
        ? { lbl: "CET1 Capital (Regulatory)", val: formatCompactMoney(valuation.cet1_capital, ccy), cls: "fin-bridge-subtotal" }
        : null,
    ].filter(Boolean);

    valCardHtml = `
      <div class="fin-val-card">
        <div class="fin-val-head">
          <strong>Bank Valuation &amp; Equity → TBV → CET1 Bridge</strong>
          ${valuation.equity_warning ? `<span class="doc-sub">${esc(valuation.equity_warning)}</span>` : ""}
          ${valuation.intangibles_carried_from ? `<span class="doc-sub">TBV uses intangibles from ${esc(valuation.intangibles_carried_from)}.</span>` : ""}
          <span class="doc-sub">Book Value = Total Equity − NCI − AT1 · TBV = Book Value − Intangibles${valuation.bs_period ? ` · BS ${esc(valuation.bs_period)}` : ""}</span>
        </div>
        ${
          tiles.length
            ? `<div class="fin-val-grid">${tiles
                .map(
                  (t) => `
              <div class="fin-val-tile">
                <div class="fin-val-k">${esc(t.k)}</div>
                <div class="fin-val-v">${esc(t.v)}</div>
                <div class="fin-val-sub">${t.subHtml != null ? t.subHtml : esc(t.sub)}</div>
              </div>
            `
                )
                .join("")}</div>`
            : ""
        }
        ${
          bridgeRows.length
            ? `<table class="fin-bridge-table"><tbody>${bridgeRows
                .map((r) => `<tr class="${r.cls}"><td>${esc(r.lbl)}</td><td>${esc(r.val)}</td></tr>`)
                .join("")}</tbody></table>`
            : ""
        }
      </div>
    `;
  } else if (isCorp && valuation && valuation.template === "corporate") {
    const isNetCash = valuation.net_debt != null && Number(valuation.net_debt) < 0;
    const tiles = [
      valuation.enterprise_value != null
        ? { k: "Enterprise Value", v: formatCompactMoney(valuation.enterprise_value, ccy), sub: valuation.fx_rate && valuation.fx_rate !== 1 ? `FX ${valuation.market_currency}→${ccy} @ ${valuation.fx_rate}` : `BS ${valuation.bs_period || ""}` }
        : valuation.currency_mismatch
          ? { k: "Enterprise Value", v: "—", sub: `FX rate needed (${valuation.market_currency}→${ccy})` }
          : null,
      valuation.net_debt != null
        ? { k: isNetCash ? "Net Cash" : "Net Debt", v: formatCompactMoney(isNetCash ? Math.abs(valuation.net_debt) : valuation.net_debt, ccy), sub: `Debt ${formatCompactMoney(valuation.total_debt, ccy)} · Cash ${formatCompactMoney(valuation.cash_and_st_investments, ccy)}` }
        : null,
      valuation.ebitda != null
        ? { k: valuation.flow_is_ltm ? "LTM EBITDA" : `${valuation.flow_period || "FY"} EBITDA`, v: formatCompactMoney(valuation.ebitda, ccy), sub: "Operating Income + D&A" }
        : null,
      valuation.ev_to_ebitda != null
        ? { k: "EV / EBITDA", v: `${Number(valuation.ev_to_ebitda).toFixed(1)}x`, sub: valuation.flow_period || "LTM" }
        : null,
      valuation.ev_to_revenue != null
        ? { k: "EV / Sales", v: `${Number(valuation.ev_to_revenue).toFixed(1)}x`, sub: valuation.flow_period || "LTM" }
        : null,
      valuation.ev_to_fcf != null
        ? { k: "EV / FCF", v: `${Number(valuation.ev_to_fcf).toFixed(1)}x`, sub: valuation.flow_period || "LTM" }
        : null,
      valuation.net_debt_to_ebitda != null
        ? { k: "Net Debt / EBITDA", v: isNetCash ? `Net Cash (${Number(valuation.net_debt_to_ebitda).toFixed(2)}x)` : `${Number(valuation.net_debt_to_ebitda).toFixed(2)}x`, sub: "Financial debt basis" }
        : null,
      valuation.operating_lease_liabilities != null
        ? { k: "Op. Leases (Memo)", v: formatCompactMoney(valuation.operating_lease_liabilities, ccy), sub: "Excluded from EV/EBITDA" }
        : null,
    ].filter(Boolean);

    if (tiles.length) {
      valCardHtml = `
        <div class="fin-val-card">
          <div class="fin-val-head">
            <strong>Corporate Valuation &amp; Leverage Bridge</strong>
            <span class="doc-sub">EV = Market Cap + Financial Debt + NCI + Pref − Cash &amp; ST Investments${valuation.bs_period ? ` · BS ${esc(valuation.bs_period)}` : ""}${valuation.flow_period ? ` · Flows ${esc(valuation.flow_period)}` : ""}</span>
          </div>
          <div class="fin-val-grid">
            ${tiles
              .map(
                (t) => `
              <div class="fin-val-tile">
                <div class="fin-val-k">${esc(t.k)}</div>
                <div class="fin-val-v">${esc(t.v)}</div>
                <div class="fin-val-sub">${esc(t.sub)}</div>
              </div>
            `
              )
              .join("")}
          </div>
        </div>
      `;
    }
  }

  if (!ratios.length || !periods.length) {
    return `${valCardHtml}<div class="empty-state">No analytical ratios available for this issuer yet.</div>`;
  }

  const chartHtml = renderFinancialsChartSvg(ratios, periods, chartKeys);
  const chartSet = new Set(chartKeys);
  const headerCells = periods
    .map((p) => {
      const sub = p === "LTM" && ltmMeta?.as_of_period ? ltmMeta.as_of_period : factsData?.period_meta?.[p]?.period_end || "";
      return `<th>${esc(p)}${sub ? `<div class="xbrl-sub">${esc(sub)}</div>` : ""}</th>`;
    })
    .join("");

  let lastSec = "";
  const bodyRows = ratios
    .map((r) => {
      let secHeader = "";
      if (r.section && r.section !== lastSec) {
        lastSec = r.section;
        secHeader = `<tr class="fin-row-abstract"><td colspan="${periods.length + 1}">${esc(r.section)}</td></tr>`;
      }
      const rKey = String(r.key || r.label || "");
      const isCharted = chartSet.has(rKey);
      const cells = periods
        .map((p) => {
          const cell = r.values?.[p];
          if (!cell || cell.val == null) return `<td class="fin-num">—</td>`;
          const v = Number(cell.val);
          let txt = "—";
          let numCls = "fin-num";
          if (r.format === "pct") txt = `${v.toFixed(1)}%`;
          else if (r.format === "bps") {
            const signedBps = r.key === "cet1_mda_headroom_bps";
            txt = `${signedBps && v > 0 ? "+" : ""}${Math.round(v)} bps`;
            if (signedBps) numCls += v >= 0 ? " fin-num-pos" : " fin-num-neg";
          } else if (r.format === "pp") {
            txt = `${v > 0 ? "+" : ""}${v.toFixed(1)} pp`;
            numCls += v > 0 ? " fin-num-pos" : v < 0 ? " fin-num-neg" : "";
          } else if (r.format === "multiple") txt = `${v.toFixed(2)}x`;
          else txt = formatCompactMoney(v, cell.unit || r.unit || "");
          return `<td class="${numCls}" title="${esc(cell.formula || r.formula || "")}">${esc(txt)}</td>`;
        })
        .join("");
      return `${secHeader}<tr class="${isCharted ? "fin-row-charted" : ""}"><td title="${esc(r.formula || "")}"><span class="fin-label-wrap"><button type="button" class="fin-chart-btn${isCharted ? " active" : ""}" data-chart-row="${esc(rKey)}" title="Plot on chart">▤</button><span class="fin-label">${esc(r.label)}</span></span></td>${cells}</tr>`;
    })
    .join("");

  return `
    ${valCardHtml}
    ${chartHtml}
    <div class="table-card">
      <div class="table-scroll">
        <table class="fin-table fin-as-reported" id="company-xbrl-table">
          <thead><tr><th>Metric</th>${headerCells}</tr></thead>
          <tbody>${bodyRows}</tbody>
        </table>
      </div>
    </div>
  `;
}

export function renderAsReportedTableHtml(
  data,
  { metricMode = "values", order = "asc", range = "4y", inlineYoy = false, chartKeys = [] } = {}
) {
  const rawPeriods = Array.isArray(data?.periods) ? data.periods : [];
  const isQuarterly = data?.periodicity === "quarterly" || data?.periodicity === "interim";
  const periods = sliceFinancialPeriods(rawPeriods, data?.period_meta, { order, range, isQuarterly });
  const periodMeta = data?.period_meta || {};
  const rows = Array.isArray(data?.rows) ? data.rows : [];
  const checks = Array.isArray(data?.checks) ? data.checks : [];
  const scaleLabel = String(data?.scale_label || "");

  if (!periods.length || !rows.length) {
    return `<div class="empty-state">No as-reported ${esc(data?.periodicity || "annual")} data for this statement yet.</div>`;
  }

  const chartSet = new Set(Array.isArray(chartKeys) ? chartKeys : []);
  const chartHtml = renderFinancialsChartSvg(rows, periods, chartKeys, { scaleLabel });

  const warnByPeriod = {};
  for (const chk of checks) {
    if (chk.status && chk.status !== "pass") {
      warnByPeriod[chk.period] = warnByPeriod[chk.period] || [];
      warnByPeriod[chk.period].push(`${chk.parent_label}: diff ${chk.diff}`);
    }
  }

  const { theadHtml, colClasses } = buildFinancialTableThead(periods, periodMeta, {
    labelTitle: "Line Item",
    order,
    warnByPeriod,
    showTieout: true,
  });
  const denseCls = periods.length > 8 ? " fin-table-dense" : "";

  const bodyRows = rows
    .map((r) => {
      const depth = Math.max(0, Math.min(Number(r.depth || 0), 5));
      const padLeft = 10 + depth * 14;
      if (r.is_abstract) {
        return `<tr class="fin-row-abstract"><td colspan="${periods.length + 1}" style="padding-left:${padLeft}px">${esc(r.label)}</td></tr>`;
      }
      const rKey = String(r.key || r.concept || r.label || "");
      const isCharted = chartSet.has(rKey);
      const rowCls = [r.is_total ? "fin-row-total" : "", isCharted ? "fin-row-charted" : ""]
        .filter(Boolean)
        .join(" ");
      const cellsHtml = periods
        .map((p, colIdx) => {
          const cell = r.values?.[p];
          const extraColCls = colClasses[colIdx] ? ` ${colClasses[colIdx]}` : "";
          if (!cell) return `<td class="fin-num${extraColCls}">—</td>`;
          let txt = "—";
          let numCls = `fin-num${extraColCls}`;
          if (metricMode === "pct_rev") {
            txt = cell.pct_of_rev != null ? `${Number(cell.pct_of_rev).toFixed(1)}%` : "—";
          } else if (metricMode === "yoy") {
            if (cell.yoy_pct != null) {
              const v = Number(cell.yoy_pct);
              txt = `${v > 0 ? "+" : ""}${v.toFixed(1)}%`;
              numCls += v > 0 ? " fin-num-pos" : v < 0 ? " fin-num-neg" : "";
            }
          } else {
            txt = formatAccountingNumber(cell.val, {
              scaleLabel,
              isPerShare: Boolean(r.is_per_share),
              isShares: Boolean(r.is_shares),
              unit: cell.unit || data?.unit || "",
            });
            if (cell.derived) txt += " ~";
          }
          const inlineYoyHtml =
            inlineYoy && metricMode === "values" && cell.yoy_pct != null
              ? (() => {
                  const yv = Number(cell.yoy_pct);
                  const cls = yv > 0 ? " pos" : yv < 0 ? " neg" : "";
                  return `<span class="fin-inline-yoy${cls}">${yv > 0 ? "+" : ""}${yv.toFixed(1)}%</span>`;
                })()
              : "";
          const tieMark =
            cell.tie_out === "warn"
              ? ` <span class="fin-tieout-warn" title="Calculation subtotal mismatch">⚠</span>`
              : "";
          const title = `${r.concept || ""} · ${cell.duration || ""} · ${cell.end || ""}${cell.document_id ? " · Click to inspect source" : ""}`;
          const locAttr = cell.locator ? ` data-jump-locator="${esc(cell.locator)}"` : "";
          const cellId = `ar:${rKey}:${p}`;
          const isActiveProof =
            Boolean(state.proofOpen && state.proofTarget?.cellId === cellId);
          const activeCls = isActiveProof ? " proof-cell-active" : "";
          const proofAttrs = cell.document_id
            ? ` data-proof-cell="${esc(cellId)}" data-proof-row="${esc(rKey)}" data-proof-period="${esc(p)}" data-proof-label="${esc(r.label || "")}" data-proof-val="${cell.val ?? ""}" data-proof-displayed="${esc(txt)}" data-proof-printed="${esc(cell.printed_value || "")}" data-proof-scale="${cell.source_scale ?? ""}" data-proof-unit="${esc(cell.unit || data?.unit || "")}" data-proof-form="${esc(cell.form_type || periodMeta[p]?.form_type || "")}" data-proof-filed="${esc(cell.filing_date || "")}" data-proof-fpe="${esc(cell.filing_period_end || "")}" data-proof-end="${esc(cell.end || "")}" data-proof-derived="${cell.derived ? "1" : ""}" data-proof-concept="${esc(r.concept || "")}" data-proof-fact-id="${esc(cell.fact_id || "")}"`
            : "";
          return cell.document_id
            ? `<td class="${numCls}"><button type="button" class="xbrl-link${activeCls}" title="${esc(title)}" data-jump-doc="${esc(cell.document_id)}"${locAttr}${proofAttrs}>${esc(txt)}</button>${tieMark}${inlineYoyHtml}</td>`
            : `<td class="${numCls}" title="${esc(title)}">${esc(txt)}${tieMark}${inlineYoyHtml}</td>`;
        })
        .join("");

      return `<tr class="${rowCls}"><td style="padding-left:${padLeft}px" title="${esc(r.concept || "")}"><span class="fin-label-wrap"><button type="button" class="fin-chart-btn${isCharted ? " active" : ""}" data-chart-row="${esc(rKey)}" title="Plot on chart">▤</button><span class="fin-label">${esc(r.label)}</span></span></td>${cellsHtml}</tr>`;
    })
    .join("");

  return `
    ${chartHtml}
    <div class="table-card">
      <div class="table-scroll" data-fin-autoscroll="${order === "asc" ? "right" : "left"}">
        <table class="fin-table fin-as-reported${denseCls}" id="company-xbrl-table">
          ${theadHtml}
          <tbody>${bodyRows}</tbody>
        </table>
      </div>
    </div>
  `;
}

export function renderAsReportedErrorBannerHtml(errorMsg) {
  if (!errorMsg) return "";
  return `<div class="xbrl-inline-bar" role="alert"><div class="doc-sub" style="color:var(--warn, #d97706);">As-reported statements unavailable (${esc(errorMsg)}) — showing standardized summary</div><div class="toolbar-actions"><button type="button" class="btn btn-xs" id="retry-as-reported-btn">Retry</button></div></div>`;
}

function segmentShade(delta) {
  return delta === null || delta === undefined ? "" : delta >= 0 ? "pos" : "neg";
}

/** Tables of revenue and profit by segment, product and region, with share, growth and tie-out. */
export function renderSegmentsPaneHtml(segments, { order = "asc" } = {}) {
  const blocks = Array.isArray(segments?.blocks) ? segments.blocks : [];
  if (!blocks.length) {
    return `<div class="empty-state">This issuer reports no segment breakdown for this period type.</div>`;
  }
  return blocks
    .map((block) => {
      const periods = order === "desc" ? [...block.periods] : [...block.periods].reverse();
      const isRevenue = block.metric === "revenue";
      const heading = `${block.title} · ${isRevenue ? "Revenue" : "Operating income"}`;
      const newest = block.periods[0];
      const rows = block.rows
        .filter((r) => periods.some((p) => r.values[p]))
        .map((r) => {
          const nested = r.level ? " seg-nested" : "";
          const cells = periods
            .map((p) => {
              const cell = r.values[p];
              if (!cell) return `<td class="num">—</td>`;
              const sub = isRevenue ? cell.yoy_pct : cell.margin_pct;
              const subText =
                sub === null || sub === undefined
                  ? ""
                  : isRevenue
                    ? `${sub >= 0 ? "+" : ""}${sub.toFixed(1)}%`
                    : `${sub.toFixed(1)}% margin`;
              const share =
                isRevenue && cell.share_pct !== undefined ? `${cell.share_pct.toFixed(1)}% of revenue` : "";
              return `<td class="num" title="${esc(share)}">${esc(formatNumber(cell.val, block.unit))}${subText ? `<span class="seg-sub ${isRevenue ? segmentShade(sub) : ""}">${esc(subText)}</span>` : ""}</td>`;
            })
            .join("");
          return `<tr class="seg-${esc(r.role)}"><th scope="row" class="seg-label${nested}">${esc(r.label)}</th>${cells}</tr>`;
        })
        .join("");
      const totals = periods
        .map((p) => `<td class="num">${block.totals[p] === undefined ? "—" : esc(formatNumber(block.totals[p], block.unit))}</td>`)
        .join("");
      const open = periods.filter((p) => !block.checks[p]?.ties);
      const derived = periods.filter((p) => block.checks[p]?.derived);
      const regrouped = periods.filter((p) => block.checks[p]?.regrouped);
      const notes = [
        open.length
          ? `The lines do not add up to the reported total in ${open.join(", ")}: the issuer leaves part of it unallocated.`
          : regrouped.length
            ? ""
            : "All lines add up to the reported total.",
        regrouped.length ? `${regrouped.join(", ")} used a different grouping, shown here in the newest one.` : "",
        derived.length ? `${derived.join(", ")} calculated as full year minus nine months.` : "",
      ].filter(Boolean);
      const source = block.document_ids?.[newest];
      return `
        <section class="seg-block">
          <div class="seg-head">
            <h3>${esc(heading)}</h3>
            ${source ? `<button type="button" class="btn btn-xs" data-jump-doc="${esc(source)}">Source filing ${esc(newest)}</button>` : ""}
          </div>
          <div class="table-scroll">
            <table class="fin-table seg-table">
              <thead><tr><th scope="col">${esc({ segment: "Segment", product: "Product", region: "Region" }[block.axis] || "")}</th>${periods.map((p) => `<th scope="col" class="num">${esc(p)}</th>`).join("")}</tr></thead>
              <tbody>${rows}</tbody>
              <tfoot><tr><th scope="row">Reported total</th>${totals}</tr></tfoot>
            </table>
          </div>
          <p class="doc-sub">${esc(notes.join(" "))}</p>
        </section>`;
    })
    .join("");
}

/** Plain change text for one line of the latest results: percent, points or words. */
export function resultChangeText(line) {
  if (line.change_pct !== undefined) {
    if (line.change_pct >= 1000) return `${Math.round(line.change_pct / 100 + 1)}×`;
    return `${line.change_pct > 0 ? "+" : ""}${line.change_pct.toFixed(1)}%`;
  }
  if (line.change_pp !== undefined) return `${line.change_pp > 0 ? "+" : ""}${line.change_pp.toFixed(1)} pts`;
  return line.note || "";
}

// Rising costs are not good news, so these lines carry no colour.
const RESULT_COST_KEYS = new Set(["loan_loss_provisions", "cost_to_income", "kpi:purchase_commitments"]);

function resultChangeShade(line) {
  if (RESULT_COST_KEYS.has(line.key)) return "";
  const delta = line.change_pct ?? line.change_pp;
  if (delta !== undefined) return delta > 0 ? "pos" : delta < 0 ? "neg" : "";
  if (line.note === "turned positive" || line.note === "less negative") return "pos";
  return line.note && line.note !== "break-even" ? "neg" : "";
}

function formatResultValue(val, unit) {
  if (unit === "ratio") return `${(100 * val).toFixed(1)}%`;
  if (unit === "%") return `${val.toFixed(1)}%`;
  if (String(unit).includes("/")) return `${val < 0 ? "-" : ""}${currencyPrefix(String(unit).split("/")[0])}${Math.abs(val).toFixed(2)}`;
  return formatCompactMoney(val, unit);
}

/** The newest interim result against the same period a year earlier. */
export function renderLatestResultsHtml(results) {
  const lines = Array.isArray(results?.lines) ? results.lines : [];
  if (!lines.length) return "";
  const prior = results.compared_with;
  const tiles = lines
    .map((line) => {
      const change = resultChangeText(line);
      const before = line.prior === undefined ? "" : esc(`${prior}: ${formatResultValue(line.prior, line.unit)}`);
      const open =
        line.verification_status === "unverified"
          ? line.release_match
            ? `<button type="button" class="result-release" data-jump-doc="${esc(line.release_match.document_id)}" title="The company's release prints the same number: ${esc(line.release_match.quote)}">also in release</button>`
            : `<span class="result-open" title="Read from the issuer's own document; no second source confirms it yet">unconfirmed</span>`
          : "";
      const foot = [before, open].filter(Boolean).join(" · ");
      return `<div class="result-tile"><dt>${esc(line.label)}</dt><dd><span class="result-value">${esc(formatResultValue(line.value, line.unit))}</span>${change ? ` <span class="result-change ${resultChangeShade(line)}">${esc(change)}</span>` : ""}${foot ? `<span class="result-prior">${foot}</span>` : ""}</dd></div>`;
    })
    .join("");
  const drivers = results.revenue_drivers;
  const signed = (val, unit) => `${val > 0 ? "+" : ""}${formatCompactMoney(val, unit)}`;
  const driverHtml = drivers
    ? `<p class="doc-sub">Revenue change ${esc(signed(drivers.total_change, drivers.unit))}: ${drivers.lines
        .map((l) => `${esc(l.label)} ${esc(signed(l.change, drivers.unit))}`)
        .join(" · ")}${drivers.more ? ` · ${drivers.more} more` : ""}</p>`
    : "";
  const span = (g) =>
    g.low === g.high ? formatCompactMoney(g.low, "USD") : `${formatCompactMoney(g.low, "USD")} to ${formatCompactMoney(g.high, "USD")}`;
  const source = (g) =>
    g.document_id ? ` <button type="button" class="btn btn-xs" data-jump-doc="${esc(g.document_id)}" title="${esc(g.quote || "")}">Source</button>` : "";
  const guided = results.guidance;
  const guidedShade = guided ? { above: "pos", below: "neg" }[guided.verdict] || "" : "";
  const guidanceHtml = guided
    ? `<p class="doc-sub">Revenue was <strong class="result-change ${guidedShade}">${esc(guided.verdict)}</strong> the company's own guidance of ${esc(span(guided))}.${source(guided)}</p>`
    : "";
  const outlook = results.outlook;
  const outlookHtml = outlook
    ? `<p class="doc-sub">For ${esc(outlook.period)} the company expects revenue of ${esc(span(outlook))}.${source(outlook)}</p>`
    : "";
  return `
    <section class="latest-results" aria-label="Latest results">
      <div class="seg-head"><h3>Latest results · ${esc(results.period)}${prior ? ` against ${esc(prior)}` : ""}</h3><span class="doc-sub">Period ended ${esc(results.period_end || "")}</span></div>
      <dl class="result-tiles">${tiles}</dl>
      ${driverHtml}${guidanceHtml}${outlookHtml}
    </section>`;
}

export function renderCompanyFinancialsPaneHtml({
  activeComp = null,
  selectedCompany = "",
  subtab = "pnl",
  ar = null,
  arLoading = false,
  arError = null,
  arPeriodicity = "annual",
  arCfMode = "ytd",
  arMetricMode = "values",
  facts = null,
  factsLoading = false,
  factsPeriodicity = "annual",
  valuation = null,
  order = "asc",
  range = "4y",
  inlineYoy = false,
  chartKeys = [],
} = {}) {
  const arErrorBanner = renderAsReportedErrorBannerHtml(arError);
  const availStmts = Array.isArray(ar?.available_statements) ? ar.available_statements : [];
  const hasAsReported = Boolean(ar?.has_as_reported || availStmts.length || activeComp?.has_as_reported);
  const hasCompanyFacts = Boolean(activeComp?.has_company_facts);
  const isHalfYear = activeComp?.period_scheme === "half-year";
  const interimLabel = isHalfYear ? "Interim" : "Quarterly";

  const normOrder = order === "desc" ? "desc" : "asc";
  const normRange = range === "2y" || range === "all" ? range : "4y";
  const normInlineYoy = Boolean(inlineYoy);
  const normChartKeys = Array.isArray(chartKeys) ? chartKeys : [];
  const rangeSelectHtml = (totalPeriods, isQuarterly) =>
    isQuarterly && totalPeriods > 8
      ? `<select class="btn btn-xs fin-range-select" id="fin-range-select" aria-label="Time range" title="Quarterly time range">
           <option value="2y"${normRange === "2y" ? " selected" : ""}>2Y (8Q)</option>
           <option value="4y"${normRange === "4y" ? " selected" : ""}>4Y (16Q)</option>
           <option value="all"${normRange === "all" ? " selected" : ""}>All (${totalPeriods}Q)</option>
         </select>`
      : "";
  const orderToggleHtml = `
    <div class="seg-group" role="group" aria-label="Column order">
      <button type="button" class="btn btn-xs${normOrder === "asc" ? " btn-primary" : ""}" data-fin-order="asc" title="Oldest to newest (left to right)">Old → New</button>
      <button type="button" class="btn btn-xs${normOrder === "desc" ? " btn-primary" : ""}" data-fin-order="desc" title="Newest to oldest (left to right)">New → Old</button>
    </div>
  `;

  const isBank =
    activeComp?.template === "bank" ||
    facts?.template === "bank" ||
    valuation?.template === "bank";
  const showBankCf = !isBank || subtab === "cf" || availStmts.includes("cf");
  const subtabsHtml = `
    ${renderLatestResultsHtml(ar?.latest_results || facts?.latest_results)}
    <div class="fin-subtabs" role="tablist" aria-label="Financial statement">
      ${
        hasAsReported
          ? `
            <button type="button" class="pill ${subtab === "pnl" ? "active" : ""}" data-fin-subtab="pnl">Income Statement</button>
            <button type="button" class="pill ${subtab === "bs" ? "active" : ""}" data-fin-subtab="bs">Balance Sheet</button>
            ${!isBank ? `<button type="button" class="pill ${subtab === "cf" ? "active" : ""}" data-fin-subtab="cf">Cash Flow</button>` : ""}
            ${ar?.has_segments || subtab === "segments" ? `<button type="button" class="pill ${subtab === "segments" ? "active" : ""}" data-fin-subtab="segments">Segments</button>` : ""}
          `
          : ""
      }
      ${
        hasCompanyFacts
          ? `
            <button type="button" class="pill ${subtab === "ratios" ? "active" : ""}" data-fin-subtab="ratios">${isBank ? "Capital, Ratios &amp; Valuation" : "Ratios &amp; Valuation"}</button>
            <button type="button" class="pill ${subtab === "standardized" ? "active" : ""}" data-fin-subtab="standardized">Standardized</button>
          `
          : ""
      }
      ${
        hasAsReported && isBank && showBankCf
          ? `<button type="button" class="pill ${subtab === "cf" ? "active" : ""}" data-fin-subtab="cf">Cash Flow</button>`
          : ""
      }
    </div>
  `;

  if (subtab !== "standardized" && subtab !== "ratios") {
    if (arLoading) {
      return `${subtabsHtml}<div class="empty-state">Loading financial statements…</div>`;
    }
    const periodicity = arPeriodicity || "annual";
    const periodicityToggleHtml = `
      <div class="seg-group" role="group" aria-label="Statement periodicity">
        <button type="button" class="btn btn-xs${periodicity === "annual" ? " btn-primary" : ""}" data-ar-periodicity="annual">Annual</button>
        <button type="button" class="btn btn-xs${periodicity === "quarterly" ? " btn-primary" : ""}" data-ar-periodicity="quarterly">${interimLabel}</button>
      </div>
    `;
    if (subtab === "segments" && ar) {
      return `
        ${subtabsHtml}
        ${arErrorBanner}
        <div class="xbrl-inline-bar">
          <div class="doc-sub">Segments, products and regions as tagged in SEC filings</div>
          <div class="toolbar-actions">${periodicityToggleHtml}${orderToggleHtml}</div>
        </div>
        ${renderSegmentsPaneHtml(ar.segments, { order: normOrder })}
      `;
    }
    if (ar && ar.has_as_reported) {
      const cfMode = arCfMode || "ytd";
      const metricMode =
        subtab !== "pnl" && arMetricMode === "pct_rev"
          ? "values"
          : arMetricMode || "values";
      const arPeriodsCount = Array.isArray(ar?.periods) ? ar.periods.length : 0;
      const arRowsCount = Array.isArray(ar?.rows) ? ar.rows.length : 0;
      const xlsxUrl = `/api/companies/${encodeURIComponent(selectedCompany)}/as-reported.xlsx?periodicity=${encodeURIComponent(periodicity)}&cf_mode=${encodeURIComponent(cfMode)}${periodicity === "quarterly" ? "&max_periods=20" : ""}`;
      const cfToggleHtml =
        subtab === "cf" && periodicity === "quarterly" && !isHalfYear
          ? `
            <div class="seg-group" role="group" aria-label="Cash flow mode">
              <button type="button" class="btn btn-xs${cfMode === "ytd" ? " btn-primary" : ""}" data-cf-mode="ytd">YTD (As Filed)</button>
              <button type="button" class="btn btn-xs${cfMode === "standalone" ? " btn-primary" : ""}" data-cf-mode="standalone">Standalone Q</button>
            </div>
          `
          : "";
      const metricToggleHtml = `
        <div class="seg-group" role="group" aria-label="Display mode">
          <button type="button" class="btn btn-xs${metricMode === "values" ? " btn-primary" : ""}" data-metric-mode="values">Values</button>
          ${subtab === "pnl" ? `<button type="button" class="btn btn-xs${metricMode === "pct_rev" ? " btn-primary" : ""}" data-metric-mode="pct_rev">${isBank ? "% OpInc" : "% Rev"}</button>` : ""}
          <button type="button" class="btn btn-xs${metricMode === "yoy" ? " btn-primary" : ""}" data-metric-mode="yoy">YoY %</button>
        </div>
        ${metricMode === "values" ? `<button type="button" class="btn btn-xs${normInlineYoy ? " btn-primary" : ""}" data-inline-yoy="1" title="Show YoY % inline below values">+ YoY</button>` : ""}
      `;
      const subtitleParts = [ar.title || "As-Reported Statement"];
      if (ar.scale_label) subtitleParts.push(ar.scale_label);
      subtitleParts.push("Click any figure for source filing · ▤ to chart");
      const emptyStdCta =
        (!arPeriodsCount || !arRowsCount) && periodicity === "quarterly" && hasCompanyFacts
          ? `<div class="empty-state">No as-reported ${esc(isHalfYear ? "interim" : "quarterly")} data for this statement yet.<div style="margin-top:10px;"><button type="button" class="btn btn-xs btn-primary" data-jump-standardized-q="1">View Standardized (Quarterly) →</button></div></div>`
          : null;
      return `
        ${subtabsHtml}
        <div class="xbrl-inline-bar">
          <div class="doc-sub">${esc(subtitleParts.join(" · "))}</div>
          <div class="toolbar-actions">
            ${periodicityToggleHtml}
            ${rangeSelectHtml(arPeriodsCount, periodicity === "quarterly")}
            ${cfToggleHtml}
            ${metricToggleHtml}
            ${orderToggleHtml}
            <a class="btn btn-xs" href="${esc(xlsxUrl)}" download>Download .xlsx</a>
            <button type="button" class="btn btn-xs" id="company-xbrl-copy-csv">Copy CSV</button>
            <button type="button" class="btn btn-xs" id="company-xbrl-copy-tsv">Copy Excel</button>
          </div>
        </div>
        ${emptyStdCta || renderAsReportedTableHtml(ar, { metricMode, order: normOrder, range: normRange, inlineYoy: normInlineYoy, chartKeys: normChartKeys })}
      `;
    }
    if (availStmts.length > 0 || !hasCompanyFacts) {
      const emptyPeriodLabel =
        periodicity === "quarterly" ? (isHalfYear ? "interim" : "quarterly") : "annual";
      return `
        ${subtabsHtml}
        ${arErrorBanner}
        <div class="xbrl-inline-bar">
          <div class="doc-sub">As-Reported Statement</div>
          <div class="toolbar-actions">
            ${periodicityToggleHtml}
          </div>
        </div>
        <div class="empty-state">No as-reported ${esc(emptyPeriodLabel)} data for this statement yet.</div>
      `;
    }
  }

  if (factsLoading) {
    return `${subtabsHtml}<div class="empty-state">Loading financial statements…</div>`;
  }
  const periodicity = normalizeFactsPeriodicity(factsPeriodicity);
  const f =
    facts && normalizeFactsPeriodicity(facts?.periodicity) === periodicity
      ? facts
      : null;
  const toggleHtml = `
    <div class="seg-group" role="group" aria-label="Financials periodicity">
      <button type="button" class="btn btn-xs${periodicity === "combined" ? " btn-primary" : ""}" data-facts-periodicity="combined">FY + Q</button>
      <button type="button" class="btn btn-xs${periodicity === "annual" ? " btn-primary" : ""}" data-facts-periodicity="annual">Annual</button>
      <button type="button" class="btn btn-xs${periodicity === "quarterly" ? " btn-primary" : ""}" data-facts-periodicity="quarterly">Quarterly</button>
    </div>
  `;
  if (subtab === "ratios") {
    const xlsxUrl = `/api/companies/${encodeURIComponent(selectedCompany)}/financials.xlsx?periodicity=${encodeURIComponent(periodicity)}`;
    return `
      ${subtabsHtml}
      ${arErrorBanner}
      <div class="xbrl-inline-bar">
        <div class="doc-sub">${f?.template === "bank" ? "Bank" : "Corporate"} ratios &amp; analytics${f?.ltm_meta?.as_of_period ? ` · LTM as of ${esc(f.ltm_meta.as_of_period)}` : ""}</div>
        <div class="toolbar-actions">
          ${toggleHtml}
          ${orderToggleHtml}
          <a class="btn btn-xs" href="${esc(xlsxUrl)}" download>Download .xlsx</a>
          <button type="button" class="btn btn-xs" id="company-xbrl-copy-csv">Copy CSV</button>
          <button type="button" class="btn btn-xs" id="company-xbrl-copy-tsv">Copy Excel</button>
        </div>
      </div>
      ${renderRatiosValuationPaneHtml(f, valuation, { order: normOrder, chartKeys: normChartKeys })}
    `;
  }
  if (!f || !f.has_facts) {
    return `${subtabsHtml}${arErrorBanner}<div class="empty-state">No standardized ${periodicity} facts found for this issuer.</div>`;
  }
  const rawPeriods = f.periods || [];
  const periods = sliceFinancialPeriods(rawPeriods, f.period_meta, {
    order: normOrder,
    range: normRange,
    isQuarterly: periodicity === "quarterly",
  });
  const periodMeta = f.period_meta || {};
  const rows = f.rows || [];
  const checks = f.checks || [];
  const warnChecks = checks.filter((c) => c.status && c.status !== "pass");
  const tmpl = f.template === "bank" ? "Bank" : "Corporate";
  const periodLabel =
    periodicity === "combined"
      ? "FY + Interim"
      : periodicity === "quarterly"
        ? "Quarterly"
        : "Annual";
  const xlsxUrl = `/api/companies/${encodeURIComponent(selectedCompany)}/financials.xlsx?periodicity=${encodeURIComponent(periodicity)}${periodicity === "quarterly" ? "&max_periods=20" : ""}`;
  const warnBanner = warnChecks.length
    ? `<div class="doc-sub" style="color:var(--warn, #d97706);margin-bottom:8px;">Check warning: ${esc(warnChecks.map((c) => c.message).join(" · "))}</div>`
    : "";
  const chartHtml = renderFinancialsChartSvg(rows, periods, normChartKeys);
  const chartSet = new Set(normChartKeys);
  const { theadHtml: stdTheadHtml, colClasses: stdColClasses } = buildFinancialTableThead(
    periods,
    periodMeta,
    { labelTitle: "Metric", order: normOrder }
  );
  const stdDenseCls = periods.length > 8 ? " fin-table-dense" : "";
  return `
    ${subtabsHtml}
    ${arErrorBanner}
    <div class="xbrl-inline-bar">
      <div class="doc-sub">${periodLabel} ${tmpl} financials · Click any figure for source filing · ▤ to chart</div>
      <div class="toolbar-actions">
        ${toggleHtml}
        ${rangeSelectHtml(rawPeriods.length, periodicity === "quarterly")}
        ${orderToggleHtml}
        ${
          rows.length
            ? `<a class="btn btn-xs" href="${esc(xlsxUrl)}" download>Download .xlsx</a>
               <button type="button" class="btn btn-xs" id="company-xbrl-copy-csv">Copy CSV</button>
               <button type="button" class="btn btn-xs" id="company-xbrl-copy-tsv">Copy Excel</button>`
            : ""
        }
      </div>
    </div>
    ${warnBanner}
    ${chartHtml}
    ${
      rows.length
        ? `
    <div class="table-card">
      <div class="table-scroll" data-fin-autoscroll="${normOrder === "asc" ? "right" : "left"}">
        <table class="fin-table${stdDenseCls}" id="company-xbrl-table">
          ${stdTheadHtml}
          <tbody>
            ${rows
              .map((r) => {
                const rKey = String(r.key || r.label || "");
                const isCharted = chartSet.has(rKey);
                const secLabel = STATEMENT_SECTION_LABELS[r.section] || r.statement || "";
                const labelTitle = [secLabel, r.concept].filter(Boolean).join(" · ");
                return `
              <tr class="${isCharted ? "fin-row-charted" : ""}">
                <td title="${esc(labelTitle)}"><span class="fin-label-wrap"><button type="button" class="fin-chart-btn${isCharted ? " active" : ""}" data-chart-row="${esc(rKey)}" title="Plot on chart">▤</button><span><strong>${esc(r.label)}</strong><span class="xbrl-sub"> · ${esc(secLabel)}</span></span></span></td>
                ${periods
                  .map((p, colIdx) => {
                    const cell = r.values[p];
                    const clsAttr = stdColClasses[colIdx] ? ` class="${stdColClasses[colIdx]}"` : "";
                    if (!cell) return `<td${clsAttr}>—</td>`;
                    const txt = formatNumber(cell.val, cell.unit);
                    const badge =
                      cell.verification_status && cell.verification_status !== "verified"
                        ? " !"
                        : cell.basis === "derived"
                          ? " ~"
                          : "";
                    const title = `${r.concept || ""} · ${cell.source_method || "xbrl"} · ${cell.basis || "reported"} · ${cell.verification_status || "verified"}`;
                    const jumpLoc =
                      cell.locator && !String(cell.locator).startsWith("esef:")
                        ? String(cell.locator)
                        : "";
                    const cellId = `std:${rKey}:${p}`;
                    const isActiveProof =
                      Boolean(state.proofOpen && state.proofTarget?.cellId === cellId);
                    const activeCls = isActiveProof ? " proof-cell-active" : "";
                    const proofAttrs = cell.document_id
                      ? ` data-proof-cell="${esc(cellId)}" data-proof-row="${esc(rKey)}" data-proof-period="${esc(p)}" data-proof-label="${esc(r.label || "")}" data-proof-val="${cell.val ?? ""}" data-proof-displayed="${esc(txt + badge)}" data-proof-printed="${esc(cell.printed_value || "")}" data-proof-scale="${cell.scale ?? ""}" data-proof-unit="${esc(cell.unit || "")}" data-proof-form="${esc(cell.form || "")}" data-proof-filed="${esc(cell.filed || "")}" data-proof-fpe="" data-proof-end="${esc(cell.end || "")}" data-proof-derived="${cell.basis === "derived" ? "1" : ""}" data-proof-concept="${esc(r.concept || "")}"`
                      : "";
                    return cell.document_id
                      ? `<td${clsAttr}><button type="button" class="xbrl-link${activeCls}" title="${esc(title)}" data-jump-doc="${esc(cell.document_id)}"${jumpLoc ? ` data-jump-locator="${esc(jumpLoc)}"` : ""}${proofAttrs}>${esc(txt + badge)}</button></td>`
                      : `<td${clsAttr} title="${esc(title)}">${esc(txt + badge)}</td>`;
                  })
                  .join("")}
              </tr>
            `;
              })
              .join("")}
          </tbody>
        </table>
      </div>
    </div>
    `
        : `<div class="empty-state">${
            periodicity === "quarterly"
              ? "No standardized quarterly facts found for this issuer yet."
              : "No standardized annual facts found for this issuer yet."
          }</div>`
    }
  `;
}

function findProofCellComponents(rowKey, period) {
  const ar =
    state.companyAsReportedSourceKey === state.selectedCompany ? state.companyAsReported : null;
  if (!ar || !Array.isArray(ar.rows)) return null;
  const row = ar.rows.find((r) => String(r.key || r.concept || r.label || "") === String(rowKey));
  const cell = row?.values?.[period];
  return Array.isArray(cell?.components) && cell.components.length ? cell.components : null;
}

export function renderSourceProofDockHtml({
  open = false,
  heightPx = 340,
  viewMode = "extracted",
  loading = false,
  error = null,
  target = null,
  activeOperandIdx = -1,
  docDetail = null,
  sectionData = null,
  anchor = null,
} = {}) {
  if (!open || !target) return "";
  const doc = docDetail?.document || null;
  const mime = String(doc?.source_mime || "").toLowerCase();
  const isPdf = mime.includes("pdf");
  const hasRaw = Boolean(doc?.has_raw_artifact);
  const activeOp =
    activeOperandIdx >= 0 && Array.isArray(target.components) && target.components[activeOperandIdx]
      ? target.components[activeOperandIdx]
      : null;

  const effDocId = activeOp?.document_id || target.documentId || "";
  const effLocator = activeOp ? activeOp.locator || "" : target.locator || "";
  const effPrinted = activeOp
    ? activeOp.printed_value || ""
    : anchor?.printed_text || target.printedValue || "";
  const effScale = activeOp
    ? activeOp.source_scale ?? target.sourceScale
    : target.sourceScale ?? null;
  const effUnit = activeOp?.unit || target.unit || "";
  const effVal = activeOp ? activeOp.val : target.val;
  const effDisplayed = activeOp
    ? formatNumber(activeOp.val, effUnit)
    : target.displayedText || "";
  const effForm = activeOp?.form_type || doc?.display_form_type || target.formType || "";
  const effFiled = activeOp?.filing_date || doc?.filing_date || target.filingDate || "";
  const effFpe = activeOp?.filing_period_end || doc?.period_end || target.filingPeriodEnd || "";
  const effEnd = activeOp?.end || target.periodEnd || "";

  const recLine = buildProofReconciliation({
    printedValue: effPrinted,
    sourceScale: effScale,
    unit: effUnit,
    val: effVal,
    displayedText: effDisplayed,
  });
  const isComp = isComparativeSource({ filingPeriodEnd: effFpe, periodEnd: effEnd });
  const locText = effLocator || sectionData?.locator || "";
  const provParts = [effForm, effFiled ? `Filed ${effFiled}` : "", locText].filter(Boolean);
  const pdfRawUrl = isPdf && effDocId ? buildPdfRawUrl(effDocId, locText) : "";
  const pageImageUrl = isPdf && anchor?.page_image_url ? String(anchor.page_image_url) : "";
  const pageImageSrc = pageImageUrl ? (pdfImageBlobCache.get(pageImageUrl) || pageImageUrl) : "";
  const effViewMode = viewMode === "image" && !pageImageUrl ? "extracted" : viewMode;
  const pdfPageMatch = /^page:(\d+)$/i.exec(String(locText || ""));
  const pdfBtnLabel = pdfPageMatch ? `Open PDF p. ${pdfPageMatch[1]} ↗` : "Open PDF ↗";
  const safeExtUrl = isSafeHttpsUrl(doc?.source_url) ? doc.source_url : "";
  const modeToggleHtml =
    isPdf && (hasRaw || pageImageUrl)
      ? `
        <div class="segmented" role="group" aria-label="Proof view mode">
          ${pageImageUrl ? `<button type="button" class="seg-btn ${effViewMode === "image" ? "active" : ""}" data-proof-mode="image">Page Image</button>` : ""}
          <button type="button" class="seg-btn ${effViewMode === "extracted" ? "active" : ""}" data-proof-mode="extracted">Highlighted Text</button>
          ${hasRaw ? `<button type="button" class="seg-btn ${effViewMode === "pdf" ? "active" : ""}" data-proof-mode="pdf">Original PDF</button>` : ""}
        </div>
      `
      : "";

  const operandsHtml =
    Array.isArray(target.components) && target.components.length
      ? `
        <div class="proof-dock-operands" role="group" aria-label="Derived formula operands">
          <span class="proof-prov-chip">Derived formula:</span>
          ${target.components
            .map((op, idx) => {
              const sign = idx === 0 && op.operator === "+" ? "" : `${op.operator || "+"} `;
              const isAct = idx === activeOperandIdx;
              const opVal = op.printed_value || formatNumber(op.val, op.unit || effUnit);
              return `<button type="button" class="proof-operand-btn${isAct ? " active" : ""}" data-proof-operand="${idx}">${esc(`${sign}${op.label}: ${opVal}`)}</button>`;
            })
            .join("")}
        </div>
      `
      : "";

  let bodyHtml = "";
  if (loading) {
    bodyHtml = `<div class="empty-state">Loading source proof…</div>`;
  } else if (error) {
    bodyHtml = `<div class="empty-state">Unable to load source filing: ${esc(error)}</div>`;
  } else if (effViewMode === "image" && isPdf && pageImageSrc) {
    const bbox = anchor?.bbox;
    const hasBbox =
      bbox &&
      Number.isFinite(Number(bbox.x)) &&
      Number.isFinite(Number(bbox.y)) &&
      Number.isFinite(Number(bbox.w)) &&
      Number.isFinite(Number(bbox.h));
    const bboxStyle = hasBbox
      ? `left:${(Number(bbox.x) * 100).toFixed(2)}%;top:${(Number(bbox.y) * 100).toFixed(2)}%;width:${(Number(bbox.w) * 100).toFixed(2)}%;height:${(Number(bbox.h) * 100).toFixed(2)}%;`
      : "";
    const imgNoticeParts = [];
    if (target.derived && !activeOp) {
      imgNoticeParts.push("Derived figure — verify against underlying components or filing.");
    }
    if (!hasBbox) {
      imgNoticeParts.push("Page-level visual proof (exact cell highlight unavailable on this page).");
    }
    const imgNoticeHtml = imgNoticeParts.length
      ? `<div class="proof-dock-notice">${esc(imgNoticeParts.join(" "))}</div>`
      : "";
    bodyHtml = `
      ${imgNoticeHtml}
      <div class="pdf-proof-stage">
        <div class="pdf-proof-canvas">
          <img class="pdf-proof-img" src="${esc(pageImageSrc)}" alt="${esc(`Source filing ${locText || "page"}`)}" />
          ${hasBbox ? `<div class="pdf-proof-bbox" style="${bboxStyle}" aria-label="Highlighted source number"></div>` : ""}
        </div>
      </div>
    `;
  } else if (effViewMode === "pdf" && isPdf && hasRaw && pdfRawUrl) {
    bodyHtml = `<iframe class="proof-dock-frame" data-proof-frame-key="${esc(pdfRawUrl)}" src="${esc(pdfRawUrl)}" title="Source filing PDF"></iframe>`;
  } else if (sectionData?.markdown) {
    const noticeParts = [];
    if (target.derived && !activeOp) {
      noticeParts.push("Derived figure — verify against underlying components or filing.");
    }
    if (!locText) {
      noticeParts.push("Section-level anchor unavailable for this filing; showing opening section.");
    } else if (isPdf && !effPrinted && !effVal) {
      noticeParts.push("Page-level anchor only.");
    }
    if (!hasRaw && isPdf) {
      noticeParts.push("Original PDF artifact unavailable locally.");
    }
    const noticeHtml = noticeParts.length
      ? `<div class="proof-dock-notice">${esc(noticeParts.join(" "))}</div>`
      : "";
    const rendered = renderMarkdown(
      sectionData.markdown,
      "",
      sectionData.title || "",
      {
        isPdfLayout: isPdf,
        highlightTarget: {
          label: target.label || "",
          printedValue: effPrinted,
          val: typeof effVal === "number" ? effVal : null,
          sourceScale: typeof effScale === "number" ? effScale : null,
          tableIdx: Number.isInteger(anchor?.table_idx) ? anchor.table_idx : null,
          rowIdx: Number.isInteger(anchor?.row_idx) ? anchor.row_idx : null,
          colIdx: Number.isInteger(anchor?.col_idx) ? anchor.col_idx : null,
        },
      }
    );
    bodyHtml = `${noticeHtml}<div class="md-content">${rendered}</div>`;
  } else {
    bodyHtml = `<div class="empty-state">No extracted section text available for this filing.${safeExtUrl ? ` <a href="${esc(safeExtUrl)}" target="_blank" rel="noopener noreferrer">View at source ↗</a>` : ""}</div>`;
  }

  return `
    <section class="proof-dock" id="source-proof-dock" aria-label="Source proof" style="height:${Math.max(200, Math.min(700, Number(heightPx) || 340))}px">
      <div class="proof-dock-resize" id="proof-dock-resize" role="separator" aria-orientation="horizontal" aria-label="Resize source proof panel"></div>
      <div class="proof-dock-head">
        <div class="proof-dock-meta">
          <span class="proof-dock-title">${esc(target.label || "Source Proof")}${target.period ? ` · ${esc(target.period)}` : ""}</span>
          ${recLine ? `<span class="proof-rec-pill">${esc(recLine)}</span>` : ""}
          ${provParts.length ? `<span class="proof-prov-chip">${esc(provParts.join(" · "))}</span>` : ""}
          ${isComp ? `<span class="badge badge-amber">Comparative column in later filing</span>` : ""}
          ${anchor && Number(anchor.match_count) > 1 ? `<span class="badge badge-muted">1 of ${Number(anchor.match_count)}</span>` : ""}
          ${target.derived ? `<span class="badge badge-muted">Derived</span>` : ""}
        </div>
        <div class="toolbar-actions">
          ${modeToggleHtml}
          ${pdfRawUrl && hasRaw ? `<a href="${esc(pdfRawUrl)}" target="_blank" rel="noopener noreferrer" class="btn btn-xs">${esc(pdfBtnLabel)}</a>` : ""}
          ${sectionData?.citation ? `<button type="button" class="btn btn-xs" id="proof-copy-citation-btn">Copy Citation</button>` : ""}
          ${effDocId ? `<button type="button" class="btn btn-xs" id="proof-open-reader-btn">Open full filing ↗</button>` : ""}
          <button type="button" class="btn btn-ghost btn-xs" id="proof-close-btn" aria-label="Close source proof">×</button>
        </div>
      </div>
      ${operandsHtml}
      <div class="proof-dock-body" id="proof-dock-body">${bodyHtml}</div>
    </section>
  `;
}

const pdfImageBlobCache = new Map();

async function ensureCachedPdfPageImage(url) {
  if (!url) return;
  if (pdfImageBlobCache.has(url)) return;
  if (typeof fetch !== "function" || typeof FileReader !== "function") {
    return;
  }
  try {
    const resp = await fetch(url, { credentials: "same-origin" });
    if (!resp.ok) return;
    const blob = await resp.blob();
    const dataUrl = await new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result || ""));
      reader.onerror = () => reject(reader.error || new Error("read failed"));
      reader.readAsDataURL(blob);
    });
    if (!dataUrl) return;
    if (pdfImageBlobCache.size >= 24) {
      const oldestKey = pdfImageBlobCache.keys().next().value;
      if (oldestKey) pdfImageBlobCache.delete(oldestKey);
    }
    pdfImageBlobCache.set(url, dataUrl);
  } catch {
    // Fallback to direct <img> src if fetch fails.
  }
}

function scrollProofHitIntoView() {
  const body = document.getElementById("proof-dock-body");
  if (!body) return;
  const hit = body.querySelector(".pdf-proof-bbox, mark.proof-hit, .pdf-line-hit, .proof-cell-hit");
  if (hit && typeof hit.scrollIntoView === "function") {
    hit.scrollIntoView({ behavior: "auto", block: "center", inline: "center" });
  }
  const img = body.querySelector("img.pdf-proof-img");
  if (img && !img.complete) {
    img.addEventListener(
      "load",
      () => {
        const bboxEl = body.querySelector(".pdf-proof-bbox");
        if (bboxEl && typeof bboxEl.scrollIntoView === "function") {
          bboxEl.scrollIntoView({ behavior: "auto", block: "center", inline: "center" });
        }
      },
      { once: true }
    );
  }
}

function closeSourceProof({ replaceUrl = true } = {}) {
  if (!state.proofOpen) return;
  ++state.proofSeq;
  state.proofOpen = false;
  state.proofTarget = null;
  state.proofActiveOperandIdx = -1;
  state.proofDocDetail = null;
  state.proofSectionData = null;
  state.proofAnchor = null;
  state.proofLoading = false;
  state.proofError = null;
  updateUrl(replaceUrl);
  renderCompaniesView();
}

async function openSourceProof(target, { operandIdx = -1, replaceUrl = true } = {}) {
  if (!target?.documentId) return;
  const reqId = ++state.proofSeq;
  state.proofOpen = true;
  state.proofTarget = target;
  state.proofActiveOperandIdx = operandIdx;
  state.proofAnchor = null;
  state.proofLoading = true;
  state.proofError = null;
  state.proofViewMode = "extracted";
  updateUrl(replaceUrl);
  renderCompaniesView();

  const activeOp =
    operandIdx >= 0 && Array.isArray(target.components) && target.components[operandIdx]
      ? target.components[operandIdx]
      : null;
  const docId = activeOp?.document_id || target.documentId;
  const locator = activeOp ? activeOp.locator || "" : target.locator || "";
  const printedVal = activeOp ? activeOp.printed_value || "" : target.printedValue || "";
  const val = activeOp ? activeOp.val : target.val;
  const scale = activeOp ? activeOp.source_scale ?? target.sourceScale : target.sourceScale;
  const factId = activeOp ? activeOp.fact_id || "" : target.factId || "";
  const periodEnd = activeOp ? activeOp.end || "" : target.periodEnd || "";

  try {
    const locQs = new URLSearchParams({ locate: "1" });
    if (locator) locQs.set("locator", locator);
    if (factId) locQs.set("fact_id", factId);
    if (target.concept) locQs.set("concept", target.concept);
    if (target.label) locQs.set("label", target.label);
    if (printedVal) locQs.set("printed_value", printedVal);
    if (typeof val === "number" && Number.isFinite(val)) locQs.set("val", String(val));
    if (typeof scale === "number" && scale > 0) locQs.set("source_scale", String(scale));
    if (periodEnd) locQs.set("period_end", periodEnd);
    if (target.period) locQs.set("period", target.period);

    const [detail, anchor] = await Promise.all([
      apiGetCached(`/api/documents/${encodeURIComponent(docId)}`),
      apiGetCached(`/api/documents/${encodeURIComponent(docId)}/section?${locQs}`).catch(() => null),
    ]);
    if (reqId !== state.proofSeq) return;
    state.proofDocDetail = detail;
    state.proofAnchor = anchor;
    if (anchor?.page_image_url) {
      state.proofViewMode = "image";
      await ensureCachedPdfPageImage(anchor.page_image_url);
      if (reqId !== state.proofSeq) return;
    }
    const chosenLoc =
      anchor?.locator || locator || chooseInitialSection(detail.outline || [], "");
    const secQs = new URLSearchParams();
    if (chosenLoc) secQs.set("locator", chosenLoc);
    const secData = await apiGetCached(`/api/documents/${encodeURIComponent(docId)}/section?${secQs}`);
    if (reqId !== state.proofSeq) return;
    state.proofSectionData = secData;
    state.proofLoading = false;
    renderCompaniesView();
    scrollProofHitIntoView();
  } catch (err) {
    if (reqId !== state.proofSeq) return;
    state.proofLoading = false;
    state.proofError = err.message || "Request failed";
    renderCompaniesView();
  }
}

function extractProofTargetFromButton(btn) {
  const rowKey = btn.dataset.proofRow || "";
  const period = btn.dataset.proofPeriod || "";
  const rawVal = btn.dataset.proofVal;
  const rawScale = btn.dataset.proofScale;
  const parsedVal = rawVal !== undefined && rawVal !== "" ? Number(rawVal) : null;
  const parsedScale = rawScale !== undefined && rawScale !== "" ? Number(rawScale) : null;
  return {
    cellId: btn.dataset.proofCell || "",
    documentId: btn.dataset.jumpDoc || "",
    locator: btn.dataset.jumpLocator || "",
    rowKey,
    period,
    label: btn.dataset.proofLabel || "",
    val: Number.isFinite(parsedVal) ? parsedVal : null,
    displayedText: btn.dataset.proofDisplayed || btn.textContent.trim(),
    printedValue: btn.dataset.proofPrinted || "",
    sourceScale: Number.isFinite(parsedScale) && parsedScale > 0 ? parsedScale : null,
    unit: btn.dataset.proofUnit || "",
    formType: btn.dataset.proofForm || "",
    filingDate: btn.dataset.proofFiled || "",
    filingPeriodEnd: btn.dataset.proofFpe || "",
    periodEnd: btn.dataset.proofEnd || "",
    derived: btn.dataset.proofDerived === "1",
    concept: btn.dataset.proofConcept || "",
    factId: btn.dataset.proofFactId || "",
    components: findProofCellComponents(rowKey, period),
  };
}

function renderCompanyFinancialsPane() {
  const activeComp = state.selectedCompany
    ? findCompany(state.selectedCompany)
    : null;
  const ar =
    state.companyAsReportedSourceKey === state.selectedCompany ? state.companyAsReported : null;
  const facts =
    state.companyFactsSourceKey === state.selectedCompany ? state.companyFacts : null;
  return renderCompanyFinancialsPaneHtml({
    activeComp,
    selectedCompany: state.selectedCompany || "",
    subtab: state.companyFinSubtab || "pnl",
    ar,
    arLoading: Boolean(state.companyAsReportedLoading),
    arError: state.companyAsReportedError,
    arPeriodicity: state.companyAsReportedPeriodicity || "annual",
    arCfMode: state.companyAsReportedCfMode || "ytd",
    arMetricMode: state.companyAsReportedMetricMode || "values",
    facts,
    factsLoading: Boolean(state.companyFactsLoading),
    factsPeriodicity: state.companyFactsPeriodicity,
    valuation: state.companyMarket?.valuation || null,
    order: state.companyFinOrder,
    range: state.companyFinRange,
    inlineYoy: state.companyFinInlineYoy,
    chartKeys: state.companyFinChartKeys,
  });
}

export function renderCompanyHeaderHtml(activeComp, { nextEvent = null, embedded = false } = {}) {
  const docCount = Number(activeComp?.document_count || 0);
  const sourcesLabel = formatAdaptersSummary(activeComp?.adapters);
  const nextEv = nextEvent || activeComp?.next_event || null;
  const nextLabelParts = [];
  if (nextEv?.date) nextLabelParts.push(nextEv.date);
  if (nextEv?.summary) nextLabelParts.push(nextEv.summary);
  else if (nextEv?.type) nextLabelParts.push(formatEventType(nextEv.type));
  const nextPillHtml = nextLabelParts.length
    ? `<button type="button" class="next-event-pill" data-jump-events="1" title="View upcoming events">Next: ${esc(nextLabelParts.join(" · "))}</button>`
    : "";
  const manageLinkHtml = embedded
    ? `<a href="/?view=companies" class="btn btn-ghost btn-xs manage-alerts-link">Manage alerts →</a>`
    : "";
  const actionsHtml =
    nextPillHtml || manageLinkHtml
      ? `<div class="matrix-head-actions">${nextPillHtml}${manageLinkHtml}</div>`
      : "";
  return `
    <div class="matrix-head">
      <div>
        <h1 class="matrix-title">${esc(activeComp?.name || "")} <span class="badge badge-blue">${esc(activeComp?.ticker || activeComp?.source_key || "")}</span></h1>
        <div class="doc-sub">
          ${docCount} filings · Sources: ${esc(sourcesLabel)}
          ${activeComp?.latest_filing_date ? ` · Latest: ${esc(activeComp.latest_filing_date)}` : ""}
        </div>
      </div>
      ${actionsHtml}
    </div>
  `;
}

function formatMarketPrice(val, currency) {
  if (val == null || !Number.isFinite(Number(val))) return "—";
  const num = Number(val);
  const symMap = { USD: "$", EUR: "€", GBP: "£", HKD: "HK$", AUD: "A$", KRW: "₩", JPY: "¥", CHF: "CHF " };
  const prefix = symMap[String(currency || "").toUpperCase()] || (currency ? `${currency} ` : "");
  const decimals = Math.abs(num) >= 1000 ? 0 : Math.abs(num) >= 10 ? 2 : 3;
  return `${prefix}${num.toLocaleString(undefined, { minimumFractionDigits: decimals, maximumFractionDigits: decimals })}`;
}

function formatMarketCap(val, currency) {
  if (val == null || !Number.isFinite(Number(val)) || Number(val) <= 0) return "";
  const num = Number(val);
  const symMap = { USD: "$", EUR: "€", GBP: "£", HKD: "HK$", AUD: "A$", KRW: "₩", JPY: "¥" };
  const prefix = symMap[String(currency || "").toUpperCase()] || "";
  if (num >= 1e12) return `${prefix}${(num / 1e12).toFixed(2)}T`;
  if (num >= 1e9) return `${prefix}${(num / 1e9).toFixed(1)}B`;
  if (num >= 1e6) return `${prefix}${(num / 1e6).toFixed(0)}M`;
  return `${prefix}${num.toFixed(0)}`;
}

function formatSignedPct(val) {
  if (val == null || !Number.isFinite(Number(val))) return "—";
  const num = Number(val);
  const sign = num > 0 ? "+" : "";
  return `${sign}${num.toFixed(2)}%`;
}

function adjustmentUnavailable(data) {
  return [data, data?.summary].some(
    item => item?.status === "adjusted_unavailable" || item?.price_basis === "unavailable"
  );
}

export function renderMarketChartSvg(marketData) {
  if (adjustmentUnavailable(marketData)) {
    return '<div class="doc-sub" role="status">Split-adjusted prices are unavailable because providers use different adjustment methods.</div>';
  }
  if (state.marketChartLoading && !Array.isArray(marketData?.series)) {
    return `<div class="doc-sub">Loading price chart…</div>`;
  }
  const basis = marketData?.price_basis ?? marketData?.summary?.price_basis;
  const series = Array.isArray(marketData?.series) ? marketData.series : [];
  if (series.length < 2) {
    return `<div class="doc-sub">Not enough historical bars to plot chart.</div>`;
  }
  const W = 720;
  const H = 200;
  const padL = 54;
  const padR = 14;
  const padT = 16;
  const padB = 26;
  const plotW = W - padL - padR;
  const plotH = H - padT - padB;

  const closes = series.map((p) => Number(p.close));
  const minC = Math.min(...closes);
  const maxC = Math.max(...closes);
  const spanC = maxC > minC ? maxC - minC : Math.max(1, minC * 0.1);
  const lo = minC - spanC * 0.06;
  const hi = maxC + spanC * 0.06;

  const xFor = (i) => padL + (i / (series.length - 1)) * plotW;
  const yFor = (v) => padT + ((hi - v) / (hi - lo)) * plotH;

  const pointsAttr = series.map((p, i) => `${xFor(i).toFixed(1)},${yFor(Number(p.close)).toFixed(1)}`).join(" ");
  const areaPath = `M ${xFor(0).toFixed(1)},${(padT + plotH).toFixed(1)} L ${pointsAttr
    .split(" ")
    .join(" L ")} L ${xFor(series.length - 1).toFixed(1)},${(padT + plotH).toFixed(1)} Z`;

  const isUp = closes[closes.length - 1] >= closes[0];
  const strokeColor = isUp ? "var(--ok, #16a34a)" : "var(--danger, #dc2626)";

  const dateToIdx = new Map(series.map((p, i) => [p.date, i]));
  const markers = Array.isArray(marketData?.markers) ? marketData.markers : [];
  const markerNodes = markers
    .map((m) => {
      let idx = dateToIdx.get(m.date);
      if (idx === undefined) {
        idx = series.findIndex((p) => p.date >= m.date);
      }
      if (idx < 0 || idx >= series.length) return "";
      const cx = xFor(idx).toFixed(1);
      const cy = yFor(Number(series[idx].close)).toFixed(1);
      const code = esc(m.code || "E");
      const cls = m.kind === "earnings" ? "mkt-pin-e" : m.kind === "split" ? "mkt-pin-s" : "mkt-pin-d";
      const moveTxt = m.move_1d_pct != null ? ` (${formatSignedPct(m.move_1d_pct)})` : "";
      const title = esc(`${m.date} · ${m.label || m.kind}${moveTxt}`);
      const jumpAttr = m.kind === "earnings" ? ` data-jump-events="1"` : "";
      return `
        <g class="mkt-pin ${cls}"${jumpAttr}>
          <title>${title}</title>
          <circle cx="${cx}" cy="${cy}" r="7"></circle>
          <text x="${cx}" y="${(Number(cy) + 3).toFixed(1)}" text-anchor="middle">${code}</text>
        </g>
      `;
    })
    .join("");

  const ccy = marketData?.summary?.currency || "";
  const midVal = (lo + hi) / 2;
  const firstDate = series[0].date;
  const midDate = series[Math.floor(series.length / 2)].date;
  const lastDate = series[series.length - 1].date;

  const chartLabel =
    basis === "unadjusted" || basis === "raw"
      ? "Unadjusted EOD price chart"
      : "Split-adjusted EOD price chart";

  return `
    <svg class="mkt-svg" viewBox="0 0 ${W} ${H}" role="img" aria-label="${esc(chartLabel)}">
      <line x1="${padL}" y1="${padT}" x2="${W - padR}" y2="${padT}" class="mkt-grid"/>
      <line x1="${padL}" y1="${(padT + plotH / 2).toFixed(1)}" x2="${W - padR}" y2="${(padT + plotH / 2).toFixed(1)}" class="mkt-grid"/>
      <line x1="${padL}" y1="${padT + plotH}" x2="${W - padR}" y2="${padT + plotH}" class="mkt-grid"/>
      <text x="${padL - 6}" y="${padT + 4}" text-anchor="end" class="mkt-axis">${esc(formatMarketPrice(hi, ccy))}</text>
      <text x="${padL - 6}" y="${(padT + plotH / 2 + 4).toFixed(1)}" text-anchor="end" class="mkt-axis">${esc(formatMarketPrice(midVal, ccy))}</text>
      <text x="${padL - 6}" y="${padT + plotH + 4}" text-anchor="end" class="mkt-axis">${esc(formatMarketPrice(lo, ccy))}</text>
      <text x="${padL}" y="${H - 6}" text-anchor="start" class="mkt-axis">${esc(firstDate)}</text>
      <text x="${(padL + plotW / 2).toFixed(1)}" y="${H - 6}" text-anchor="middle" class="mkt-axis">${esc(midDate)}</text>
      <text x="${W - padR}" y="${H - 6}" text-anchor="end" class="mkt-axis">${esc(lastDate)}</text>
      <path d="${areaPath}" fill="${strokeColor}" fill-opacity="0.09"></path>
      <polyline points="${pointsAttr}" fill="none" stroke="${strokeColor}" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"></polyline>
      ${markerNodes}
    </svg>
  `;
}

export function renderMarketHeaderStrip(marketData) {
  const s = marketData?.summary;
  if (adjustmentUnavailable(marketData)) return renderMarketChartSvg(marketData);
  if (!s || s.close == null) return "";
  const ccy = s.currency || "";
  const pill = (label, val) => {
    if (val == null) return "";
    const cls = val >= 0 ? "pos" : "neg";
    return `<span class="mkt-chip"><em>${esc(label)}</em> <strong class="mkt-delta ${cls}">${esc(formatSignedPct(val))}</strong></span>`;
  };
  const mcap = formatMarketCap(s.market_cap, ccy);
  const hasValYield = marketData?.valuation?.total_shareholder_yield_pct != null;
  const yieldChip =
    !hasValYield && s.ttm_yield_pct != null
      ? `<span class="mkt-chip" title="${esc(s.ttm_dividend != null ? `TTM dividend: ${ccy ? ccy + " " : ""}${s.ttm_dividend}` : "TTM dividend yield")}"><em>Div Yield</em> <strong>${esc(Number(s.ttm_yield_pct).toFixed(2))}%</strong></span>`
      : "";
  const activeBuybacks = Array.isArray(state.companyCapitalReturns?.active_buybacks)
    ? state.companyCapitalReturns.active_buybacks
    : [];
  const topBuyback = activeBuybacks[0] || null;
  const buybackChip = topBuyback
    ? (() => {
        const bAmt =
          topBuyback.authorized_amount != null
            ? formatMarketCap(topBuyback.authorized_amount, topBuyback.currency || "")
            : "";
        const bEnd = topBuyback.window_end ? ` thru ${topBuyback.window_end}` : "";
        const bText = [bAmt, bEnd.trim()].filter(Boolean).join(" ") || "Active";
        return `<span class="mkt-chip" title="${esc(topBuyback.window_note || "Active share buyback programme")}"><em>Buyback</em> <strong>${esc(bText)}</strong></span>`;
      })()
    : "";
  const rangeBar =
    s.low_52w != null && s.high_52w != null && s.range_52w_pct != null
      ? `<span class="mkt-range" title="52-week range">
           <span class="mono">${esc(formatMarketPrice(s.low_52w, ccy))}</span>
           <span class="mkt-range-track"><span class="mkt-range-dot" style="left:${Math.max(0, Math.min(100, Number(s.range_52w_pct)))}%"></span></span>
           <span class="mono">${esc(formatMarketPrice(s.high_52w, ccy))}</span>
         </span>`
      : "";
  const provParts = [s.market_exchange, s.as_of, s.provider].filter(Boolean);
  const chartBlock = state.marketChartOpen
    ? `
      <div class="mkt-chart-box">
        <div class="mkt-chart-head">
          <div class="mkt-range-tabs">
            ${["1y", "3y", "5y", "max"]
              .map(
                (rk) =>
                  `<button type="button" class="pill ${state.marketRange === rk ? "active" : ""}" data-mkt-range="${rk}">${rk.toUpperCase()}</button>`
              )
              .join("")}
          </div>
          <div class="mkt-legend">
            <span class="mkt-leg-dot mkt-leg-e">E</span> Earnings
            <span class="mkt-leg-dot mkt-leg-d">D</span> Div
            <span class="mkt-leg-dot mkt-leg-s">S</span> Split
          </div>
        </div>
        ${renderMarketChartSvg(marketData)}
      </div>
    `
    : "";

  return `
    <div class="mkt-strip-wrap">
      <div class="mkt-strip">
        <div class="mkt-price-block">
          <span class="mkt-price mono">${esc(formatMarketPrice(s.close, ccy))}</span>
          ${s.change_1d_pct != null ? `<span class="mkt-delta ${s.change_1d_pct >= 0 ? "pos" : "neg"}">${esc(formatSignedPct(s.change_1d_pct))}</span>` : ""}
        </div>
        <div class="mkt-chips">
          ${pill("1M", s.change_1m_pct)}
          ${pill("YTD", s.change_ytd_pct)}
          ${pill("1Y", s.change_1y_pct)}
          ${mcap ? `<span class="mkt-chip"><em>Mkt Cap</em> <strong>${esc(mcap)}</strong></span>` : ""}
          ${renderValuationChipsHtml(marketData?.valuation)}
          ${yieldChip}
          ${buybackChip}
        </div>
        ${rangeBar}
        <div class="mkt-strip-right">
          ${provParts.length ? `<span class="mkt-prov">${esc(provParts.join(" · "))}</span>` : ""}
          <button type="button" class="btn btn-xs" id="toggle-mkt-chart-btn">${state.marketChartOpen ? "Hide chart ▴" : "Chart ▾"}</button>
        </div>
      </div>
      ${chartBlock}
    </div>
  `;
}

function renderCapitalReturnsSection(capData) {
  if (!capData) return "";
  const divs = Array.isArray(capData.dividends) ? capData.dividends : [];
  const buybacks = Array.isArray(capData.buybacks) ? capData.buybacks : [];
  const mktUp = capData.upcoming_market_dividend || null;
  if (!divs.length && !buybacks.length && !mktUp) return "";

  const parts = [];
  if (divs.length || mktUp) {
    const rows = divs.slice(0, 12).map((d) => {
      const amt =
        d.amount != null
          ? `${d.currency ? d.currency + " " : ""}${Number(d.amount).toFixed(4).replace(/\.?0+$/, "")}`
          : "—";
      const exTxt = d.ex_date
        ? d.ex_date_basis === "derived_us_t1"
          ? `${d.ex_date} (est. T+1)`
          : d.ex_date
        : "—";
      const link = isSafeHttpsUrl(d.source_url)
        ? `<a href="${esc(d.source_url)}" target="_blank" rel="noopener noreferrer" class="event-link">Filing ↗</a>`
        : "—";
      return `<tr>
        <td class="mono">${esc(exTxt)}</td>
        <td class="mono">${esc(d.pay_date || "—")}</td>
        <td class="mono">${esc(amt)}</td>
        <td><span class="badge badge-muted">${esc(formatEventType(d.kind || "regular"))}</span></td>
        <td>${link}</td>
      </tr>`;
    });
    if (!divs.length && mktUp && (mktUp.ex_date || mktUp.pay_date)) {
      rows.push(`<tr>
        <td class="mono">${esc(mktUp.ex_date || "—")}</td>
        <td class="mono">${esc(mktUp.pay_date || "—")}</td>
        <td class="mono">—</td>
        <td><span class="badge badge-muted">Secondary</span></td>
        <td><span class="doc-sub">${esc(mktUp.provider || "market")}</span></td>
      </tr>`);
    }
    if (rows.length) {
      parts.push(`
        <div class="events-section">
          <div class="events-section-head">Dividends <span class="badge badge-muted">${rows.length}</span></div>
          <div class="filing-table-wrap">
            <table class="filing-table events-table">
              <thead><tr><th>Ex-Date</th><th>Pay Date</th><th>Amount</th><th>Type</th><th>Source</th></tr></thead>
              <tbody>${rows.join("")}</tbody>
            </table>
          </div>
        </div>
      `);
    }
  }
  if (buybacks.length) {
    const bRows = buybacks.slice(0, 12).map((b) => {
      const amt =
        b.authorized_amount != null ? formatMarketCap(b.authorized_amount, b.currency || "") : "—";
      const win = [b.window_start || "", b.window_end ? `→ ${b.window_end}` : ""]
        .filter(Boolean)
        .join(" ");
      const winCell = win || b.window_note || "—";
      const link = isSafeHttpsUrl(b.source_url)
        ? `<a href="${esc(b.source_url)}" target="_blank" rel="noopener noreferrer" class="event-link">Filing ↗</a>`
        : "—";
      return `<tr>
        <td class="mono">${esc(b.announced_date || "—")}</td>
        <td><span class="badge badge-muted">${esc(formatEventType(b.event_kind || "announced"))}</span></td>
        <td class="mono">${esc(amt)}</td>
        <td class="mono">${esc(winCell)}</td>
        <td>${link}</td>
      </tr>`;
    });
    parts.push(`
      <div class="events-section">
        <div class="events-section-head">Share Buybacks <span class="badge badge-muted">${bRows.length}</span></div>
        <div class="filing-table-wrap">
          <table class="filing-table events-table">
            <thead><tr><th>Date</th><th>Milestone</th><th>Authorization</th><th>Window</th><th>Source</th></tr></thead>
            <tbody>${bRows.join("")}</tbody>
          </table>
        </div>
      </div>
    `);
  }
  return parts.join("");
}

function renderEarningsReactionsSection(marketData) {
  const reactions = Array.isArray(marketData?.reactions) ? marketData.reactions : [];
  if (!reactions.length) return "";
  const avg = marketData?.avg_abs_earnings_move_pct;
  const fmtCell = (val) => {
    if (val == null) return `<td class="mono">—</td>`;
    const cls = val >= 0 ? "pos" : "neg";
    return `<td class="mono mkt-delta ${cls}">${esc(formatSignedPct(val))}</td>`;
  };
  return `
    <div class="events-section">
      <div class="events-section-head">
        Earnings Reactions <span class="badge badge-muted">${reactions.length}</span>
        ${avg != null ? `<span class="badge badge-blue">Avg |1D| ${esc(Number(avg).toFixed(2))}%</span>` : ""}
      </div>
      <div class="filing-table-wrap">
        <table class="filing-table events-table">
          <thead>
            <tr><th>Date</th><th>Period</th><th>Window</th><th>1D Move</th><th>5D Drift</th><th>30D Drift</th></tr>
          </thead>
          <tbody>
            ${reactions
              .map(
                (r) => `
              <tr>
                <td class="mono">${esc(r.date || "—")}</td>
                <td><strong>${esc(r.period || "Earnings")}</strong></td>
                <td class="doc-sub">${esc(r.window || r.timing || "—")}</td>
                ${fmtCell(r.move_1d_pct)}
                ${fmtCell(r.drift_5d_pct)}
                ${fmtCell(r.drift_30d_pct)}
              </tr>
            `
              )
              .join("")}
          </tbody>
        </table>
      </div>
    </div>
  `;
}

async function loadCompanyMarketRange(sourceKey, rangeKey, { signal, bypassCache = false } = {}) {
  const reqId = ++state.marketSeq;
  state.marketRange = rangeKey;
  const effectiveSignal = signal ?? state.companyAbortController?.signal;
  const url = `/api/companies/${encodeURIComponent(sourceKey)}/market?range=${encodeURIComponent(rangeKey)}`;
  if (!bypassCache) {
    const cached = responseCache.get(url);
    if (cached !== undefined) {
      if (state.selectedCompany === sourceKey) {
        state.companyMarket = cached;
        state.marketChartLoading = false;
        renderCompaniesView();
      }
      return;
    }
  }
  state.marketChartLoading = true;
  renderCompaniesView();
  try {
    const data = await apiGetCached(url, { signal: effectiveSignal, bypassCache });
    if (reqId !== state.marketSeq || state.selectedCompany !== sourceKey) return;
    state.companyMarket = data;
    state.marketChartLoading = false;
    renderCompaniesView();
  } catch (err) {
    if (isAbortError(err) || reqId !== state.marketSeq || state.selectedCompany !== sourceKey) return;
    state.marketChartLoading = false;
    renderCompaniesView();
  }
}

export function renderCompanyFilingsPaneHtml({
  activeComp,
  companyDocs,
  familyFilter = "",
  companyDocsError = null,
  companyDocsLoading = false,
}) {
  if (companyDocsLoading) {
    return `<div class="empty-state">Loading filings…</div>`;
  }
  if (companyDocsError) {
    return `
      <div class="empty-state">
        <p>Failed to load filings: ${esc(companyDocsError)}</p>
        <button type="button" class="btn" id="retry-company-docs-btn">Retry</button>
      </div>
    `;
  }
  const docs = Array.isArray(companyDocs) ? companyDocs : [];
  const pills = buildFamilyPills(docs);
  const visibleDocs = familyFilter
    ? docs.filter((d) => (d.form_family || "other") === familyFilter)
    : docs;
  const totalCount = Number(activeComp?.document_count || 0);
  const truncatedNote =
    totalCount > docs.length
      ? `<div class="doc-sub">Showing ${docs.length} of ${totalCount} filings</div>`
      : "";
  return `
      <div class="filter-pills">
        ${pills
          .map(
            (p) =>
              `<button type="button" class="pill ${familyFilter === p.key ? "active" : ""}" data-family="${esc(p.key)}">${esc(p.label)} (${p.count})</button>`
          )
          .join("")}
      </div>
      ${truncatedNote}
      ${
        visibleDocs.length
          ? `
        <div class="filing-table-wrap">
          <table class="filing-table">
            <thead>
              <tr><th>Form</th><th>Filed</th><th>Period</th><th>Title</th><th>Source</th></tr>
            </thead>
            <tbody>
              ${visibleDocs.map((d) => renderDocumentRow(d)).join("")}
            </tbody>
          </table>
        </div>
      `
          : `<div class="empty-state">No filings stored for this filter yet.</div>`
      }
      `;
}

export function syncCompanyRailActiveState(listEl, selectedCompany, unknownCompany, bankCompsActive = false) {
  if (!listEl) return;
  const isLatestActive = selectedCompany === null && !unknownCompany && !bankCompsActive;
  listEl.querySelectorAll("[data-select-latest]").forEach((el) => {
    el.classList.toggle("active", isLatestActive);
  });
  listEl.querySelectorAll("[data-select-bank-comps]").forEach((el) => {
    el.classList.toggle("active", Boolean(bankCompsActive));
  });
  listEl.querySelectorAll("[data-select-company]").forEach((el) => {
    el.classList.toggle("active", Boolean(selectedCompany) && el.dataset.selectCompany === selectedCompany);
  });
}

function renderCompaniesView({ resetMatrixScroll = false } = {}) {
  syncNavTabs();
  const main = document.getElementById("main-content");
  if (!main) return;
  const filterVal = (document.getElementById("company-filter-input")?.value || "").toLowerCase();
  const activeComp = state.selectedCompany
    ? findCompany(state.selectedCompany)
    : null;
  const coverage = formatCompanyCoverage(state.companies);
  const hasScopeFlags = state.companies.some(
    (c) => c.is_holding !== undefined || c.is_watchlist !== undefined
  );
  const holdingsCount = hasScopeFlags ? state.companies.filter((c) => Boolean(c.is_holding)).length : 0;
  const watchlistCount = hasScopeFlags ? state.companies.filter((c) => Boolean(c.is_watchlist)).length : 0;

  let rightPaneHtml = "";
  if (state.bankCompsActive) {
    const paneWidth =
      main.querySelector(".matrix-pane")?.clientWidth ||
      (main.clientWidth > 860 ? main.clientWidth - 310 : main.clientWidth);
    rightPaneHtml = renderBankCompsPaneHtml({
      chartWidth: paneWidth - (paneWidth > 600 ? 82 : 58),
      data: state.bankComps,
      loading: state.bankCompsLoading,
      error: state.bankCompsError,
      sort: state.bankCompsSort,
      scope: state.bankCompsScope,
    });
  } else if (state.unknownCompany) {
    rightPaneHtml = `
      <div class="empty-state">
        <p><strong>${esc(state.unknownCompany)}</strong> is not in your filings coverage.</p>
        <button type="button" class="btn" id="unknown-back-latest">View Latest filings</button>
      </div>
    `;
  } else if (!activeComp) {
    rightPaneHtml = renderLatestFeedPane();
  } else {
    const preloadedNext =
      state.companyCalendar && !state.companyCalendar.unavailable
        ? state.companyCalendar.calendar?.upcoming?.[0] || null
        : null;
    const nextEvent = preloadedNext || activeComp.next_event || null;

    rightPaneHtml = `
      ${renderCompanyHeaderHtml(activeComp, { nextEvent, embedded: Boolean(state.me?.embedded) })}
      ${renderMarketHeaderStrip(state.companyMarket)}
      <div class="dossier-tabs" role="tablist" aria-label="Company sections">
        <button type="button" role="tab" aria-selected="${state.companyTab === "filings" ? "true" : "false"}" class="dossier-tab ${state.companyTab === "filings" ? "active" : ""}" data-company-tab="filings">Filings</button>
        ${
          hasCompanyFinancials(activeComp)
            ? `<button type="button" role="tab" aria-selected="${state.companyTab === "financials" ? "true" : "false"}" class="dossier-tab ${state.companyTab === "financials" ? "active" : ""}" data-company-tab="financials">Financials</button>`
            : ""
        }
        <button type="button" role="tab" aria-selected="${state.companyTab === "events" ? "true" : "false"}" class="dossier-tab ${state.companyTab === "events" ? "active" : ""}" data-company-tab="events">Events</button>
        <button type="button" role="tab" aria-selected="${state.companyTab === "news" ? "true" : "false"}" class="dossier-tab ${state.companyTab === "news" ? "active" : ""}" data-company-tab="news">News</button>
      </div>
      ${
        state.companyTab === "events"
          ? renderCompanyCalendarPane()
          : state.companyTab === "news"
            ? renderCompanyNewsPane()
            : state.companyTab === "financials"
              ? renderCompanyFinancialsPane()
              : renderCompanyFilingsPaneHtml({
                  activeComp,
                  companyDocs: state.companyDocs,
                  familyFilter: state.familyFilter,
                  companyDocsError: state.companyDocsError,
                  companyDocsLoading: state.companyDocsLoading,
                })
      }
    `;
  }

  const showProofDock = Boolean(
    state.companyTab === "financials" && state.proofOpen && state.proofTarget
  );
  const proofDockHtml = showProofDock
    ? renderSourceProofDockHtml({
        open: true,
        heightPx: state.proofHeightPx,
        viewMode: state.proofViewMode,
        loading: state.proofLoading,
        error: state.proofError,
        target: state.proofTarget,
        activeOperandIdx: state.proofActiveOperandIdx,
        docDetail: state.proofDocDetail,
        sectionData: state.proofSectionData,
        anchor: state.proofAnchor,
      })
    : "";

  const innerMatrixHtml = `
    <div class="mobile-rail-bar">
      <button type="button" class="btn btn-xs mobile-rail-toggle" id="mobile-show-list-btn">← All ${state.companies.length} companies</button>
    </div>
    ${rightPaneHtml}
  `;
  const matrixHtml = showProofDock
    ? `<div class="matrix-scroll-area">${innerMatrixHtml}</div>${proofDockHtml}`
    : innerMatrixHtml;

  const existingLayout = main.querySelector(".companies-layout");
  let matrixPane = existingLayout?.querySelector(".matrix-pane") || null;
  const renderKey = `${state.selectedCompany || "__latest__"}:${state.companyTab}`;
  const shouldResetScroll = resetMatrixScroll || (state.lastRenderedKey && state.lastRenderedKey !== renderKey);
  state.lastRenderedKey = renderKey;

  if (existingLayout && matrixPane) {
    // Preserve the left company rail DOM, scroll position, filter input focus, and in-flight clicks.
    const prevScroller = matrixPane.querySelector(".matrix-scroll-area") || matrixPane;
    const prevScrollTop = shouldResetScroll ? 0 : prevScroller.scrollTop;
    existingLayout.classList.toggle("mobile-show-list", Boolean(state.mobileShowList));
    syncCompanyRailActiveState(
      existingLayout.querySelector(".company-list"),
      state.selectedCompany,
      state.unknownCompany,
      state.bankCompsActive
    );
    matrixPane.classList.toggle("has-proof-dock", showProofDock);
    matrixPane.innerHTML = matrixHtml;
    if (showProofDock) {
      const nextScroller = matrixPane.querySelector(".matrix-scroll-area");
      if (nextScroller) nextScroller.scrollTop = prevScrollTop;
    } else {
      matrixPane.scrollTop = prevScrollTop;
    }
  } else {
    const scopeFilterHtml = hasScopeFlags
      ? `
        <div class="rail-scope-tabs" role="group" aria-label="Filter companies by scope">
          <button type="button" class="rail-scope-btn ${state.railScope === "all" ? "active" : ""}" data-rail-scope="all">All (${state.companies.length})</button>
          <button type="button" class="rail-scope-btn ${state.railScope === "holdings" ? "active" : ""}" data-rail-scope="holdings">Holdings (${holdingsCount})</button>
          <button type="button" class="rail-scope-btn ${state.railScope === "watchlist" ? "active" : ""}" data-rail-scope="watchlist">Watchlist (${watchlistCount})</button>
        </div>
      `
      : "";
    const peerFilterHtml = state.peers.length
      ? `<button type="button" class="rail-peer-btn ${state.railScope === "peers" ? "active" : ""}" data-rail-scope="peers" title="Kept for comparison. Not in your watchlist, alerts or calendar.">Peers (${state.peers.length})</button>`
      : "";

    main.innerHTML = `
      <div class="companies-layout ${state.mobileShowList ? "mobile-show-list" : ""}">
        <aside class="company-list-pane">
          <div class="pane-search">
            <input id="company-filter-input" type="search" placeholder="Filter ${state.companies.length} companies…" value="${esc(filterVal)}" />
            <div class="pane-search-meta">
              <span>Companies</span>
              <div class="pane-search-meta-right">
                <span class="badge badge-green" id="coverage-badge">${esc(coverage.label)}</span>
                ${state.me?.embedded ? `<a class="rail-manage-link" href="/?view=companies">Manage</a>` : ""}
              </div>
            </div>
            ${scopeFilterHtml}
            ${peerFilterHtml}
          </div>
          <div class="company-list">
            ${renderCompanyListItems(filterVal)}
          </div>
        </aside>
        <section class="matrix-pane${showProofDock ? " has-proof-dock" : ""}">
          ${matrixHtml}
        </section>
      </div>
    `;

    const inp = document.getElementById("company-filter-input");
    const listEl = main.querySelector(".company-list");
    if (listEl) {
      listEl.addEventListener("click", (e) => {
        const target = e.target?.closest?.("[data-select-company], [data-select-latest], [data-select-bank-comps]");
        if (!target) return;
        if (target.hasAttribute("data-select-latest")) {
          loadLatestFeed({ replaceUrl: false });
        } else if (target.hasAttribute("data-select-bank-comps")) {
          loadBankComps({ replaceUrl: false });
        } else if (target.dataset.selectCompany) {
          selectCompany(target.dataset.selectCompany, { replaceUrl: false });
        }
      });
    }
    if (inp && listEl) {
      inp.addEventListener("input", () => {
        listEl.innerHTML = renderCompanyListItems(inp.value.toLowerCase());
      });
    }
    main.querySelectorAll("[data-rail-scope]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.railScope = btn.dataset.railScope || "all";
        main.querySelectorAll("[data-rail-scope]").forEach((b) => {
          b.classList.toggle("active", b.dataset.railScope === state.railScope);
        });
        if (listEl) {
          listEl.innerHTML = renderCompanyListItems((inp?.value || "").toLowerCase());
        }
      });
    });

    matrixPane = main.querySelector(".matrix-pane");
  }

  if (!matrixPane) return;

  matrixPane.querySelector("#mobile-show-list-btn")?.addEventListener("click", () => {
    state.mobileShowList = true;
    renderCompaniesView();
  });

  matrixPane.querySelector("#unknown-back-latest")?.addEventListener("click", () => {
    loadLatestFeed({ replaceUrl: false });
  });

  matrixPane.querySelectorAll("[data-comps-sort]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const nextKey = btn.dataset.compsSort || "p_to_tbv";
      if (state.bankCompsSort.key === nextKey) {
        state.bankCompsSort = {
          key: nextKey,
          dir: state.bankCompsSort.dir === "asc" ? "desc" : "asc",
        };
      } else {
        state.bankCompsSort = { key: nextKey, dir: nextKey === "ticker" ? "asc" : "desc" };
      }
      renderCompaniesView();
    });
  });

  matrixPane.querySelectorAll("[data-comps-scope]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.bankCompsScope = btn.dataset.compsScope === "followed" ? "followed" : "all";
      renderCompaniesView();
    });
  });

  matrixPane.querySelectorAll("[data-comps-open]").forEach((el) => {
    el.addEventListener("click", () => {
      const sk = el.dataset.compsOpen;
      if (sk) selectCompany(sk, { replaceUrl: false, explicitTab: "financials" });
    });
  });

  matrixPane.querySelector("#retry-company-docs-btn")?.addEventListener("click", () => {
    if (state.selectedCompany) {
      loadCompanyDocs(state.selectedCompany, { bypassCache: true });
    }
  });
  matrixPane.querySelector("#retry-as-reported-btn")?.addEventListener("click", () => {
    if (state.selectedCompany) {
      state.companyAsReportedError = null;
      state.companyFinSubtab = "pnl";
      loadCompanyFinancialsForTab(state.selectedCompany, { bypassCache: true });
    }
  });

  const switchCompanyTab = (tab) => {
    state.companyTab = normalizeCompanyTab(tab);
    state.activeArticle = null;
    state.articleLoading = false;
    updateUrl(true);
    if (state.selectedCompany && state.companyTab === "filings" && state.companyDocsSourceKey !== state.selectedCompany) {
      loadCompanyDocs(state.selectedCompany, { resetMatrixScroll: true });
    } else if (state.selectedCompany && state.companyTab === "events" && !state.companyCalendar) {
      loadCompanyEventsTab(state.selectedCompany, { resetMatrixScroll: true });
    } else if (state.selectedCompany && state.companyTab === "news" && !state.companyNews) {
      loadCompanyNews(state.selectedCompany, { resetMatrixScroll: true });
    } else if (
      state.selectedCompany &&
      state.companyTab === "financials" &&
      state.companyAsReportedSourceKey !== state.selectedCompany &&
      state.companyFactsSourceKey !== state.selectedCompany
    ) {
      loadCompanyFinancialsForTab(state.selectedCompany, { resetMatrixScroll: true });
    } else {
      renderCompaniesView({ resetMatrixScroll: true });
    }
  };

  matrixPane.querySelectorAll("[data-company-tab]").forEach((el) => {
    el.addEventListener("click", () => switchCompanyTab(el.dataset.companyTab));
  });
  matrixPane.querySelectorAll("[data-jump-events]").forEach((el) => {
    el.addEventListener("click", () => switchCompanyTab("events"));
  });
  matrixPane.querySelector("#toggle-mkt-chart-btn")?.addEventListener("click", () => {
    state.marketChartOpen = !state.marketChartOpen;
    if (state.marketChartOpen && state.selectedCompany && !Array.isArray(state.companyMarket?.series)) {
      loadCompanyMarketRange(state.selectedCompany, state.marketRange);
    } else {
      renderCompaniesView();
    }
  });
  matrixPane.querySelectorAll("[data-mkt-range]").forEach((el) => {
    el.addEventListener("click", () => {
      if (state.selectedCompany && el.dataset.mktRange) {
        loadCompanyMarketRange(state.selectedCompany, el.dataset.mktRange);
      }
    });
  });

  matrixPane.querySelectorAll("[data-family]").forEach((el) => {
    el.addEventListener("click", () => {
      state.familyFilter = el.dataset.family;
      updateUrl(true);
      renderCompaniesView();
    });
  });

  matrixPane.querySelectorAll("[data-open-doc]").forEach((el) => {
    el.addEventListener("click", () => openDocument(el.dataset.openDoc));
  });
  matrixPane.querySelectorAll("[data-open-external]").forEach((el) => {
    el.addEventListener("click", () => {
      const url = el.dataset.openExternal;
      if (isSafeHttpsUrl(url)) {
        window.open(url, "_blank", "noopener,noreferrer");
      }
    });
  });
  matrixPane.querySelectorAll("[data-webcast-unavailable]").forEach((el) => {
    el.addEventListener("click", () => {
      showToast("External webcast link unavailable");
    });
  });

  matrixPane.querySelectorAll("[data-open-article]").forEach((el) => {
    el.addEventListener("click", () => openNewsArticle(el.dataset.openArticle));
    el.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        openNewsArticle(el.dataset.openArticle);
      }
    });
  });
  matrixPane.querySelectorAll("[data-ext-link]").forEach((el) => {
    el.addEventListener("click", (e) => e.stopPropagation());
  });
  matrixPane.querySelector("#news-article-back")?.addEventListener("click", () => {
    state.activeArticle = null;
    state.articleLoading = false;
    renderCompaniesView();
  });

  matrixPane.querySelectorAll("[data-fin-subtab]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const next = btn.dataset.finSubtab || "pnl";
      if (next === state.companyFinSubtab) return;
      state.companyFinSubtab = next;
      state.companyFinChartKeys = [];
      if (next !== "pnl" && state.companyAsReportedMetricMode === "pct_rev") {
        state.companyAsReportedMetricMode = "values";
      }
      if (state.selectedCompany) {
        loadCompanyFinancialsForTab(state.selectedCompany);
      }
    });
  });
  matrixPane.querySelector("#fin-range-select")?.addEventListener("change", (e) => {
    const raw = e.target?.value;
    const next = raw === "2y" || raw === "all" ? raw : "4y";
    if (next === state.companyFinRange) return;
    state.companyFinRange = next;
    try {
      localStorage.setItem("earnings_watch_fin_range", next);
    } catch {
      // Ignore storage restrictions.
    }
    renderCompaniesView();
  });
  matrixPane.querySelectorAll("[data-jump-standardized-q]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.companyFinSubtab = "standardized";
      state.companyFactsPeriodicity = "quarterly";
      state.companyFinChartKeys = [];
      if (state.selectedCompany) {
        loadCompanyFactsForTab(state.selectedCompany);
      }
    });
  });
  matrixPane.querySelectorAll(".table-scroll[data-fin-autoscroll]").forEach((scrollEl) => {
    const syncShadow = () => {
      scrollEl.classList.toggle("is-scrolled-x", scrollEl.scrollLeft > 2);
    };
    scrollEl.addEventListener("scroll", syncShadow, { passive: true });
    if (scrollEl.dataset.finAutoscroll === "right" && scrollEl.scrollWidth > scrollEl.clientWidth) {
      scrollEl.scrollLeft = scrollEl.scrollWidth - scrollEl.clientWidth;
    }
    syncShadow();
  });
  matrixPane.querySelectorAll("[data-fin-order]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const next = btn.dataset.finOrder === "desc" ? "desc" : "asc";
      if (next === state.companyFinOrder) return;
      state.companyFinOrder = next;
      try {
        localStorage.setItem("earnings_watch_fin_order", next);
      } catch {
        // Ignore storage restrictions.
      }
      renderCompaniesView();
    });
  });
  matrixPane.querySelectorAll("[data-inline-yoy]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.companyFinInlineYoy = !state.companyFinInlineYoy;
      renderCompaniesView();
    });
  });
  matrixPane.querySelectorAll("[data-chart-row]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const key = btn.dataset.chartRow || "";
      if (!key) return;
      const cur = Array.isArray(state.companyFinChartKeys) ? [...state.companyFinChartKeys] : [];
      const idx = cur.indexOf(key);
      if (idx >= 0) cur.splice(idx, 1);
      else if (cur.length < 4) cur.push(key);
      else {
        cur.shift();
        cur.push(key);
      }
      state.companyFinChartKeys = cur;
      renderCompaniesView();
    });
  });
  matrixPane.querySelectorAll("[data-chart-remove]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const key = btn.dataset.chartRemove || "";
      state.companyFinChartKeys = (state.companyFinChartKeys || []).filter((k) => k !== key);
      renderCompaniesView();
    });
  });
  matrixPane.querySelector("#fin-chart-clear")?.addEventListener("click", () => {
    state.companyFinChartKeys = [];
    renderCompaniesView();
  });
  matrixPane.querySelectorAll("[data-ar-periodicity]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const next = btn.dataset.arPeriodicity === "quarterly" ? "quarterly" : "annual";
      if (next === state.companyAsReportedPeriodicity) return;
      state.companyAsReportedPeriodicity = next;
      if (state.selectedCompany) {
        loadCompanyFinancialsForTab(state.selectedCompany);
      }
    });
  });
  matrixPane.querySelectorAll("[data-cf-mode]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const next = btn.dataset.cfMode === "standalone" ? "standalone" : "ytd";
      if (next === state.companyAsReportedCfMode) return;
      state.companyAsReportedCfMode = next;
      if (state.selectedCompany) {
        loadCompanyFinancialsForTab(state.selectedCompany);
      }
    });
  });
  matrixPane.querySelectorAll("[data-metric-mode]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const next = btn.dataset.metricMode || "values";
      if (next === state.companyAsReportedMetricMode) return;
      state.companyAsReportedMetricMode = next;
      renderCompaniesView();
    });
  });
  matrixPane.querySelectorAll("[data-facts-periodicity]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const next = normalizeFactsPeriodicity(btn.dataset.factsPeriodicity);
      if (next === state.companyFactsPeriodicity && state.companyFactsSourceKey === state.selectedCompany) {
        return;
      }
      state.companyFactsPeriodicity = next;
      if (state.selectedCompany) {
        loadCompanyFactsForTab(state.selectedCompany);
      }
    });
  });
  matrixPane.querySelector("#company-xbrl-copy-csv")?.addEventListener("click", async () => {
    const tbl = document.getElementById("company-xbrl-table");
    if (tbl) {
      await navigator.clipboard.writeText(tableToDelimited(tbl, ","));
      showToast("XBRL table copied as CSV");
    }
  });
  matrixPane.querySelector("#company-xbrl-copy-tsv")?.addEventListener("click", async () => {
    const tbl = document.getElementById("company-xbrl-table");
    if (tbl) {
      await navigator.clipboard.writeText(tableToDelimited(tbl, "\t"));
      showToast("XBRL table copied for Excel");
    }
  });
  matrixPane.querySelectorAll("[data-jump-doc]").forEach((btn) => {
    btn.addEventListener("click", () => {
      if (state.companyTab === "financials" && btn.dataset.proofCell) {
        openSourceProof(extractProofTargetFromButton(btn), { replaceUrl: true });
      } else {
        openDocument(btn.dataset.jumpDoc, { locator: btn.dataset.jumpLocator || "" });
      }
    });
  });

  // Grid keyboard traversal (arrow keys move between financial cells and update open dock in place)
  const finTable = matrixPane.querySelector("#company-xbrl-table");
  if (finTable && state.companyTab === "financials") {
    const finRows = [...finTable.querySelectorAll("tbody tr")];
    finTable.addEventListener("keydown", (e) => {
      if (!["ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight"].includes(e.key)) return;
      const curBtn = e.target?.closest?.("button[data-proof-cell]");
      if (!curBtn) return;
      const curTd = curBtn.closest("td");
      const curTr = curBtn.closest("tr");
      if (!curTd || !curTr) return;
      const rIdx = finRows.indexOf(curTr);
      const cells = [...curTr.children];
      const cIdx = cells.indexOf(curTd);
      if (rIdx < 0 || cIdx < 0) return;

      let nextBtn = null;
      if (e.key === "ArrowLeft" || e.key === "ArrowRight") {
        const step = e.key === "ArrowRight" ? 1 : -1;
        for (let c = cIdx + step; c >= 0 && c < cells.length; c += step) {
          const cand = cells[c]?.querySelector("button[data-proof-cell]");
          if (cand) {
            nextBtn = cand;
            break;
          }
        }
      } else {
        const step = e.key === "ArrowDown" ? 1 : -1;
        for (let r = rIdx + step; r >= 0 && r < finRows.length; r += step) {
          const cand = finRows[r]?.children[cIdx]?.querySelector("button[data-proof-cell]");
          if (cand) {
            nextBtn = cand;
            break;
          }
        }
      }
      if (!nextBtn) return;
      e.preventDefault();
      nextBtn.focus();
      if (state.proofOpen) {
        openSourceProof(extractProofTargetFromButton(nextBtn), { replaceUrl: true });
      }
    });
  }

  // Wire Source Proof dock controls
  const proofDockEl = matrixPane.querySelector("#source-proof-dock");
  if (proofDockEl) {
    proofDockEl.querySelector("#proof-close-btn")?.addEventListener("click", () => {
      closeSourceProof({ replaceUrl: true });
    });
    proofDockEl.querySelector("#proof-open-reader-btn")?.addEventListener("click", () => {
      const t = state.proofTarget;
      const activeOp =
        state.proofActiveOperandIdx >= 0 && t?.components?.[state.proofActiveOperandIdx]
          ? t.components[state.proofActiveOperandIdx]
          : null;
      const docId = activeOp?.document_id || t?.documentId;
      const loc = activeOp ? activeOp.locator || "" : state.proofSectionData?.locator || t?.locator || "";
      if (docId) openDocument(docId, { locator: loc });
    });
    proofDockEl.querySelector("#proof-copy-citation-btn")?.addEventListener("click", async () => {
      const sec = state.proofSectionData;
      const text = [sec?.citation, sec?.viewer_url || window.location.href].filter(Boolean).join(" ");
      await navigator.clipboard.writeText(text);
      showToast("Citation copied to clipboard");
    });
    proofDockEl.querySelectorAll("[data-proof-mode]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const rawMode = btn.dataset.proofMode;
        const nextMode = rawMode === "pdf" ? "pdf" : rawMode === "image" ? "image" : "extracted";
        if (nextMode === state.proofViewMode) return;
        state.proofViewMode = nextMode;
        renderCompaniesView();
        if (nextMode === "extracted" || nextMode === "image") scrollProofHitIntoView();
      });
    });
    proofDockEl.querySelectorAll("[data-proof-operand]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const idx = Number(btn.dataset.proofOperand);
        if (!Number.isInteger(idx) || !state.proofTarget) return;
        openSourceProof(state.proofTarget, { operandIdx: idx, replaceUrl: true });
      });
    });
    const resizeHandle = proofDockEl.querySelector("#proof-dock-resize");
    resizeHandle?.addEventListener("mousedown", (e) => {
      e.preventDefault();
      const startY = e.clientY;
      const startH = proofDockEl.getBoundingClientRect().height;
      const onMove = (ev) => {
        const nextH = Math.max(200, Math.min(Math.round(window.innerHeight * 0.72), Math.round(startH + (startY - ev.clientY))));
        state.proofHeightPx = nextH;
        proofDockEl.style.height = `${nextH}px`;
      };
      const onUp = () => {
        window.removeEventListener("mousemove", onMove);
        window.removeEventListener("mouseup", onUp);
        try {
          localStorage.setItem("earnings_watch_proof_height", String(state.proofHeightPx));
        } catch {
          // Ignore storage restrictions.
        }
      };
      window.addEventListener("mousemove", onMove);
      window.addEventListener("mouseup", onUp);
    });
  }
}

const EVENT_TYPE_LABELS = {
  earnings: "Earnings",
  earnings_release: "Earnings Release",
  earnings_call: "Earnings Call",
  agm: "AGM",
  investor_day: "Investor Day",
  cmd: "Capital Markets Day",
  dividend: "Dividend",
  ex_dividend: "Ex-Dividend",
  trading_update: "Trading Update",
  sales: "Sales Update",
  conference: "Conference",
};

const TIME_HINT_LABELS = {
  before_open: "Before open",
  pre_market: "Before open",
  after_close: "After close",
  post_market: "After close",
  during_market: "During market",
  intraday: "During market",
};

function formatEventType(raw) {
  const key = String(raw || "").trim().toLowerCase();
  if (!key) return "Event";
  if (EVENT_TYPE_LABELS[key]) return EVENT_TYPE_LABELS[key];
  return key
    .split(/[_\s-]+/)
    .filter(Boolean)
    .map((p) => p[0].toUpperCase() + p.slice(1))
    .join(" ");
}

function formatEventSummary(ev) {
  const summary = String(ev?.summary || "").trim();
  if (summary) return summary;
  const typeLabel = formatEventType(ev?.type);
  const period = String(ev?.period || "").trim();
  return period ? `${typeLabel} · ${period}` : typeLabel;
}

function formatEventTiming(ev) {
  const when = String(ev?.when || "").trim();
  if (when) return when;
  const relTime = String(ev?.release_time || "").trim();
  if (relTime) {
    const relTz = String(ev?.release_tz || "").trim();
    return relTz ? `${relTime} ${relTz}` : relTime;
  }
  const legacyTime = String(ev?.time || "").trim();
  if (legacyTime) {
    const legacyTz = String(ev?.timezone || "").trim();
    return legacyTz ? `${legacyTime} ${legacyTz}` : legacyTime;
  }
  const hint = String(ev?.time_hint || "").trim().toLowerCase();
  if (hint) {
    return TIME_HINT_LABELS[hint] || hint.replace(/_/g, " ");
  }
  const bucket = String(ev?.timing_bucket || "").trim();
  if (bucket) return bucket;
  return "—";
}

function renderEventCertaintyBadge(ev, isPast = false) {
  const status = String(ev?.status || "").trim().toLowerCase();
  const certainty = String(ev?.certainty || "").trim().toLowerCase();
  if (isPast || status === "past") {
    return `<span class="badge badge-muted">Past</span>`;
  }
  if (certainty === "ir-confirmed" || status === "confirmed") {
    return `<span class="badge badge-green">Confirmed</span>`;
  }
  return `<span class="badge badge-muted">Expected</span>`;
}

function renderEventLinks(ev) {
  const links = [];
  const sourceUrl = ev?.source_url || ev?.evidence_url || "";
  if (isSafeHttpsUrl(sourceUrl)) {
    links.push(
      `<a href="${esc(sourceUrl)}" target="_blank" rel="noopener noreferrer" class="event-link">Source ↗</a>`
    );
  }
  const docs = Array.isArray(ev?.documents) ? ev.documents : [];
  for (const doc of docs) {
    if (doc && isSafeHttpsUrl(doc.url)) {
      const label = String(doc.title || doc.role || "Document").trim() || "Document";
      links.push(
        `<a href="${esc(doc.url)}" target="_blank" rel="noopener noreferrer" class="event-doc-link">${esc(label)} ↗</a>`
      );
    }
  }
  return links.length ? `<div class="event-links">${links.join("")}</div>` : `<span class="doc-sub">—</span>`;
}

function renderEventsTable(rows, isPast) {
  return `
    <div class="filing-table-wrap">
      <table class="filing-table events-table">
        <thead>
          <tr><th>Date</th><th>Event</th><th>Timing</th><th>Status</th><th>Links</th></tr>
        </thead>
        <tbody>
          ${rows
            .map(
              (ev) => `
            <tr>
              <td class="mono">${esc(ev.date || "—")}</td>
              <td><strong>${esc(formatEventSummary(ev))}</strong></td>
              <td>${esc(formatEventTiming(ev))}</td>
              <td>${renderEventCertaintyBadge(ev, isPast)}</td>
              <td>${renderEventLinks(ev)}</td>
            </tr>
          `
            )
            .join("")}
        </tbody>
      </table>
    </div>
  `;
}

function formatIrAssetCategory(category) {
  const raw = String(category || "").trim();
  if (!raw) return "Resource";
  return raw
    .split(/[_\s-]+/)
    .filter(Boolean)
    .map((p) => p[0].toUpperCase() + p.slice(1))
    .join(" ");
}

export function renderCompanyEventsHtml(calendarData) {
  const cal = calendarData?.calendar || calendarData || {};
  const upcoming = Array.isArray(cal.upcoming) ? cal.upcoming : [];
  const past = Array.isArray(cal.recent_past) ? cal.recent_past : [];
  const irAssets = Array.isArray(cal.ir_assets) ? cal.ir_assets : [];

  if (!upcoming.length && !past.length && !irAssets.length) {
    return `<div class="empty-state">No verified events or IR resources recorded for this company yet.</div>`;
  }

  const sections = [];
  if (upcoming.length) {
    sections.push(`
      <div class="events-section">
        <div class="events-section-head">Upcoming <span class="badge badge-muted">${upcoming.length}</span></div>
        ${renderEventsTable(upcoming, false)}
      </div>
    `);
  }
  if (past.length) {
    sections.push(`
      <div class="events-section">
        <div class="events-section-head">Past <span class="badge badge-muted">${past.length}</span></div>
        ${renderEventsTable(past, true)}
      </div>
    `);
  }
  const reactionsHtml = renderEarningsReactionsSection(state.companyMarket);
  if (reactionsHtml) {
    sections.push(reactionsHtml);
  }
  const capitalReturnsHtml = renderCapitalReturnsSection(state.companyCapitalReturns);
  if (capitalReturnsHtml) {
    sections.push(capitalReturnsHtml);
  }
  if (irAssets.length) {
    sections.push(`
      <div class="events-section">
        <div class="events-section-head">Issuer IR Resources <span class="badge badge-muted">${irAssets.length}</span></div>
        <div class="ir-assets-list">
          ${irAssets
            .map((asset) => {
              const title = String(asset?.title || asset?.category || "Resource").trim();
              const safeUrl = isSafeHttpsUrl(asset?.url) ? asset.url : "";
              const dateText = formatShortDate(asset?.published_date);
              const catLabel = formatIrAssetCategory(asset?.category);
              const inner = `
                <div class="ir-asset-meta">
                  <span class="badge badge-muted">${esc(catLabel)}</span>
                  <span class="mono ir-asset-date">${esc(dateText)}</span>
                </div>
                <div class="ir-asset-title">${esc(title)}${safeUrl ? ` <span class="ext-indicator" aria-hidden="true">↗</span>` : ""}</div>
              `;
              if (safeUrl) {
                return `<a class="ir-asset-card" href="${esc(safeUrl)}" target="_blank" rel="noopener noreferrer">${inner}</a>`;
              }
              return `<div class="ir-asset-card ir-asset-card-static">${inner}</div>`;
            })
            .join("")}
        </div>
      </div>
    `);
  }
  return sections.join("");
}

function renderCompanyCalendarPane() {
  if (!state.companyCalendar) {
    return `<div class="empty-state">Loading corporate events…</div>`;
  }
  if (findCompany(state.selectedCompany)?.is_peer) {
    return `<div class="empty-state">You do not follow this company; it is kept for comparison. Add it under Manage to get its calendar and alerts.</div>`;
  }
  if (state.companyCalendar.unavailable) {
    return `<div class="empty-state">Corporate events are available on the unified Earnings Watch origin.</div>`;
  }
  return renderCompanyEventsHtml(state.companyCalendar);
}

function formatShortDate(iso) {
  const raw = String(iso || "").trim();
  if (!raw) return "—";
  return raw.length >= 10 ? raw.slice(0, 10) : raw;
}

function renderNewsArticleCard(a) {
  const pubDate = formatShortDate(a.published || a.retrieved_at || a.linked_at);
  const safeUrl = isSafeHttpsUrl(a.url) ? a.url : "";
  const hasFullText = Boolean(a.id);
  const verifiedBadge = a.verified ? `<span class="badge badge-green">Verified</span>` : "";
  const originBadge = !hasFullText
    ? `<span class="badge badge-muted">${a.verified ? "Brief" : "External"}</span>`
    : "";
  const summaryHtml = a.gist
    ? `<div class="news-article-item-gist">${esc(a.gist)}</div>`
    : a.snippet
      ? `<div class="news-article-item-snippet">${esc(a.snippet)}</div>`
      : "";
  const metaHtml = `
    <div class="news-article-item-head">
      <span class="badge badge-blue">${esc((a.provider || "news").toUpperCase())}</span>
      <span class="mono news-article-date">${esc(pubDate)}</span>
      ${verifiedBadge}
      ${originBadge}
      ${a.section ? `<span class="badge badge-muted">${esc(a.section)}</span>` : ""}
      ${a.word_count ? `<span class="news-article-words">${a.word_count.toLocaleString()} words</span>` : ""}
      ${
        hasFullText && safeUrl
          ? `<a href="${esc(safeUrl)}" target="_blank" rel="noopener noreferrer" class="news-article-ext" data-ext-link="1" title="Open original article">Original ↗</a>`
          : !hasFullText && safeUrl
            ? `<span class="news-article-ext">Open ↗</span>`
            : ""
      }
    </div>
    <div class="news-article-item-title">${esc(a.headline || a.id || a.url || "")}</div>
    ${summaryHtml}
  `;
  if (hasFullText) {
    return `
      <div class="news-article-item" data-open-article="${esc(a.id)}" role="button" tabindex="0">
        ${metaHtml}
      </div>
    `;
  }
  if (safeUrl) {
    return `
      <a class="news-article-item news-article-item-external" href="${esc(safeUrl)}" target="_blank" rel="noopener noreferrer">
        ${metaHtml}
      </a>
    `;
  }
  return `
    <div class="news-article-item news-article-item-external">
      ${metaHtml}
    </div>
  `;
}

export function renderCompanyNewsHtml(newsData) {
  const articles = newsData?.articles || [];
  const mentions = newsData?.mentions || [];
  const archiveAvailable = Boolean(newsData?.news_archive_available);
  const items = newsData?.items || [];
  const digestsUrl = newsData?.digests_url;
  const header =
    digestsUrl && isSafeHttpsUrl(digestsUrl)
      ? `<div class="doc-sub" style="margin-bottom:0.75rem"><a href="${esc(digestsUrl)}" target="_blank" rel="noopener noreferrer">Open Signal Briefs digests ↗</a></div>`
      : "";

  let articlesSection = "";
  if (archiveAvailable || articles.length || mentions.length) {
    const cards = articles.length
      ? `<div class="news-article-list">
          ${articles.map((a) => renderNewsArticleCard(a)).join("")}
        </div>`
      : `<div class="empty-state">No company news articles match this company yet.</div>`;
    const mentionsDrawer = mentions.length
      ? `
      <details class="news-mentions-drawer">
        <summary>Mentioned in <span class="badge badge-muted">${mentions.length}</span></summary>
        <div class="news-article-list">
          ${mentions.map((m) => renderNewsArticleCard(m)).join("")}
        </div>
      </details>
    `
      : "";
    articlesSection = `
      <div class="news-section">
        <div class="news-section-head">Company News <span class="badge badge-muted">${articles.length}</span></div>
        ${cards}
        ${mentionsDrawer}
      </div>
    `;
  }

  const regulatorySection = `
    <div class="news-section">
      <div class="news-section-head">Regulatory &amp; IR Announcements (6-K / 8-K / HKEX / ASX / IR) <span class="badge badge-muted">${items.length}</span></div>
      ${
        items.length
          ? `
        <div class="filing-table-wrap">
          <table class="filing-table">
            <thead>
              <tr><th>Date</th><th>Form</th><th>Title</th><th>Source</th></tr>
            </thead>
            <tbody>
              ${items
                .map(
                  (d) => `
                <tr data-open-doc="${esc(d.document_id)}">
                  <td class="mono">${esc(d.filing_date || "—")}</td>
                  <td><span class="badge badge-blue">${esc(d.form_type || "")}</span></td>
                  <td>${esc(d.title || d.form_type)}</td>
                  <td><span class="badge badge-muted">${esc(formatAdapterLabel(d.adapter || ""))}</span></td>
                </tr>
              `
                )
                .join("")}
            </tbody>
          </table>
        </div>
      `
          : `<div class="empty-state">No regulatory announcements stored for this company yet.</div>`
      }
    </div>
  `;

  return `${header}${articlesSection}${regulatorySection}`;
}

function renderCompanyNewsPane() {
  if (!state.companyNews) {
    return `<div class="empty-state">Loading corporate news…</div>`;
  }
  if (state.companyNews.unavailable) {
    return `<div class="empty-state">Corporate news is available on the unified Earnings Watch origin.</div>`;
  }
  if (state.articleLoading) {
    return `<div class="empty-state">Loading archived article…</div>`;
  }
  if (state.activeArticle) {
    const a = state.activeArticle;
    const pubDate = formatShortDate(a.published || a.retrieved_at);
    const authors = Array.isArray(a.authors) && a.authors.length ? a.authors.join(", ") : "";
    const safeUrl = isSafeHttpsUrl(a.url) ? a.url : "";
    return `
      <div class="news-article-reader">
        <div class="news-article-bar">
          <button type="button" class="btn btn-xs" id="news-article-back">← Back to News</button>
          ${
            safeUrl
              ? `<a href="${esc(safeUrl)}" target="_blank" rel="noopener noreferrer" class="btn btn-xs">Open original ↗</a>`
              : ""
          }
        </div>
        <article class="news-article-card">
          <div class="news-article-meta">
            <span class="badge badge-blue">${esc((a.provider || "news").toUpperCase())}</span>
            <span class="mono">${esc(pubDate)}</span>
            ${a.section ? `<span class="badge badge-muted">${esc(a.section)}</span>` : ""}
            ${a.word_count ? `<span class="doc-sub">${a.word_count.toLocaleString()} words</span>` : ""}
          </div>
          <h2 class="news-article-title">${esc(a.headline || a.id)}</h2>
          ${authors ? `<div class="doc-sub news-article-authors">By ${esc(authors)}</div>` : ""}
          <div class="md-content">${renderMarkdown(a.body_markdown || "", "")}</div>
        </article>
      </div>
    `;
  }
  return renderCompanyNewsHtml(state.companyNews);
}

async function openNewsArticle(articleId) {
  const reqId = ++state.articleSeq;
  state.articleLoading = true;
  state.activeArticle = null;
  renderCompaniesView();
  try {
    const data = await apiGet(`/api/news-article?id=${encodeURIComponent(articleId)}`);
    if (reqId !== state.articleSeq) return;
    state.activeArticle = data;
  } catch (err) {
    if (reqId !== state.articleSeq) return;
    showToast(`Failed to load article: ${err.message}`);
    state.activeArticle = null;
  } finally {
    if (reqId === state.articleSeq) {
      state.articleLoading = false;
      renderCompaniesView();
    }
  }
}

async function loadCompanyDocs(
  sourceKey,
  { signal, bypassCache = false, resetMatrixScroll = false } = {}
) {
  const reqId = ++state.docsSeq;
  const effectiveSignal = signal ?? state.companyAbortController?.signal;
  const qs = new URLSearchParams({ source_key: sourceKey, limit: "200" });
  const url = `/api/documents?${qs}`;

  if (!bypassCache) {
    const cached = responseCache.get(url);
    if (cached && Array.isArray(cached.documents)) {
      state.companyDocs = cached.documents;
      state.companyDocsSourceKey = sourceKey;
      state.companyDocsError = null;
      state.companyDocsLoading = false;
      renderCompaniesView({ resetMatrixScroll });
      return;
    }
  }

  state.companyDocsLoading = true;
  state.companyDocsError = null;
  renderCompaniesView({ resetMatrixScroll });
  try {
    const docsData = await apiGetCached(url, { signal: effectiveSignal, bypassCache });
    if (reqId !== state.docsSeq || state.selectedCompany !== sourceKey) return;
    if (docsData && Array.isArray(docsData.documents)) {
      state.companyDocs = docsData.documents;
      state.companyDocsSourceKey = sourceKey;
      state.companyDocsError = null;
    } else {
      state.companyDocs = [];
      state.companyDocsSourceKey = null;
      state.companyDocsError = "Failed to load filings";
    }
  } catch (err) {
    if (isAbortError(err) || reqId !== state.docsSeq || state.selectedCompany !== sourceKey) return;
    state.companyDocs = [];
    state.companyDocsSourceKey = null;
    state.companyDocsError = err?.message || "Failed to load filings";
  } finally {
    if (reqId === state.docsSeq && state.selectedCompany === sourceKey) {
      state.companyDocsLoading = false;
      if (state.companyTab === "filings") renderCompaniesView();
    }
  }
}

async function loadCompanyEventsTab(
  sourceKey,
  { signal, bypassCache = false, resetMatrixScroll = false } = {}
) {
  const reqId = ++state.calendarSeq;
  const effectiveSignal = signal ?? state.companyAbortController?.signal;
  const calUrl = `/api/companies/${encodeURIComponent(sourceKey)}/calendar`;
  const capUrl = `/api/companies/${encodeURIComponent(sourceKey)}/capital-returns`;
  const mktUrl = `/api/companies/${encodeURIComponent(sourceKey)}/market?range=${encodeURIComponent(state.marketRange)}`;

  if (!bypassCache) {
    const cachedCal = responseCache.get(calUrl);
    const cachedCap = responseCache.get(capUrl);
    const cachedMkt = responseCache.get(mktUrl);
    if (cachedCal !== undefined && cachedCap !== undefined && cachedMkt !== undefined) {
      state.companyCalendar = cachedCal;
      state.companyCapitalReturns = cachedCap;
      state.companyMarket = cachedMkt;
      renderCompaniesView({ resetMatrixScroll });
      return;
    }
  }

  renderCompaniesView({ resetMatrixScroll });
  const [calData, capData, mktData] = await Promise.all([
    apiGetCached(calUrl, { signal: effectiveSignal, bypassCache }).catch((err) =>
      isAbortError(err) ? null : { unavailable: true }
    ),
    apiGetCached(capUrl, { signal: effectiveSignal, bypassCache }).catch(() => null),
    apiGetCached(mktUrl, { signal: effectiveSignal, bypassCache }).catch(() => null),
  ]);
  if (reqId !== state.calendarSeq || state.selectedCompany !== sourceKey) return;
  if (calData !== null) state.companyCalendar = calData;
  if (capData !== null) state.companyCapitalReturns = capData;
  if (mktData !== null) state.companyMarket = mktData;
  renderCompaniesView();
}

async function loadCompanyNews(
  sourceKey,
  { signal, bypassCache = false, resetMatrixScroll = false } = {}
) {
  const reqId = ++state.newsSeq;
  const effectiveSignal = signal ?? state.companyAbortController?.signal;
  const url = `/api/companies/${encodeURIComponent(sourceKey)}/news`;

  if (!bypassCache) {
    const cached = responseCache.get(url);
    if (cached !== undefined) {
      state.companyNews = cached;
      renderCompaniesView({ resetMatrixScroll });
      return;
    }
  }

  renderCompaniesView({ resetMatrixScroll });
  try {
    const data = await apiGetCached(url, { signal: effectiveSignal, bypassCache });
    if (reqId !== state.newsSeq || state.selectedCompany !== sourceKey) return;
    state.companyNews = data;
  } catch (err) {
    if (isAbortError(err) || reqId !== state.newsSeq || state.selectedCompany !== sourceKey) return;
    state.companyNews = { unavailable: true };
  }
  renderCompaniesView();
}

async function loadCompanyFinancialsForTab(
  sourceKey,
  { signal, bypassCache = false, resetMatrixScroll = false } = {}
) {
  const activeComp = findCompany(sourceKey);
  const hasCompanyFacts = Boolean(activeComp?.has_company_facts);
  let subtab = state.companyFinSubtab || "pnl";
  if ((subtab === "standardized" || subtab === "ratios") && !hasCompanyFacts) {
    subtab = "pnl";
    state.companyFinSubtab = "pnl";
  }
  const effectiveSignal = signal ?? state.companyAbortController?.signal;
  if (!state.companyMarket?.valuation) {
    loadCompanyMarketRange(sourceKey, state.marketRange, {
      signal: effectiveSignal,
      bypassCache,
    }).catch(() => {});
  }
  if (subtab === "standardized" || subtab === "ratios") {
    await loadCompanyFactsForTab(sourceKey, {
      signal: effectiveSignal,
      bypassCache,
      resetMatrixScroll,
    });
    return;
  }
  const reqId = ++state.asReportedSeq;
  const periodicity = state.companyAsReportedPeriodicity || "annual";
  const cfMode = state.companyAsReportedCfMode || "ytd";
  const maxP = periodicity === "quarterly" ? "&max_periods=20" : "";
  const url = `/api/companies/${encodeURIComponent(sourceKey)}/as-reported?statement=${encodeURIComponent(subtab)}&periodicity=${encodeURIComponent(periodicity)}&cf_mode=${encodeURIComponent(cfMode)}${maxP}`;

  if (!bypassCache) {
    const cached = responseCache.get(url);
    if (cached !== undefined) {
      state.companyAsReported = cached;
      state.companyAsReportedSourceKey = sourceKey;
      state.companyAsReportedError = null;
      state.companyAsReportedLoading = false;
      const avail = Array.isArray(cached?.available_statements) ? cached.available_statements : [];
      if (!cached?.has_as_reported && !avail.length && hasCompanyFacts) {
        state.companyFinSubtab = "standardized";
        await loadCompanyFactsForTab(sourceKey, {
          signal: effectiveSignal,
          bypassCache,
          resetMatrixScroll,
        });
        return;
      }
      renderCompaniesView({ resetMatrixScroll });
      return;
    }
  }

  state.companyAsReportedLoading = true;
  state.companyAsReportedError = null;
  renderCompaniesView({ resetMatrixScroll });
  try {
    const data = await apiGetCached(url, { signal: effectiveSignal, bypassCache });
    if (reqId !== state.asReportedSeq || state.selectedCompany !== sourceKey) return;
    state.companyAsReported = data;
    state.companyAsReportedSourceKey = sourceKey;
    const avail = Array.isArray(data?.available_statements) ? data.available_statements : [];
    if (!data?.has_as_reported && !avail.length && hasCompanyFacts) {
      state.companyFinSubtab = "standardized";
      state.companyAsReportedLoading = false;
      await loadCompanyFactsForTab(sourceKey, { signal: effectiveSignal, bypassCache });
      return;
    }
  } catch (err) {
    if (isAbortError(err) || reqId !== state.asReportedSeq || state.selectedCompany !== sourceKey) return;
    state.companyAsReported = null;
    state.companyAsReportedError = err?.message || "Request failed";
    if (hasCompanyFacts) {
      state.companyFinSubtab = "standardized";
      state.companyAsReportedLoading = false;
      await loadCompanyFactsForTab(sourceKey, { signal: effectiveSignal, bypassCache });
      return;
    }
  } finally {
    if (reqId === state.asReportedSeq && state.selectedCompany === sourceKey) {
      state.companyAsReportedLoading = false;
      renderCompaniesView();
    }
  }
}

async function loadCompanyFactsForTab(
  sourceKey,
  { signal, bypassCache = false, resetMatrixScroll = false } = {}
) {
  const reqId = ++state.factsSeq;
  const effectiveSignal = signal ?? state.companyAbortController?.signal;
  const norm = normalizeFactsPeriodicity(state.companyFactsPeriodicity);
  const url = companyFactsRequestUrl(sourceKey, norm);

  if (!bypassCache) {
    const cached = responseCache.get(url);
    if (cached !== undefined) {
      state.companyFacts = cached;
      state.companyFactsSourceKey = sourceKey;
      state.companyFactsPeriodicity = norm;
      state.companyFactsLoading = false;
      renderCompaniesView({ resetMatrixScroll });
      return;
    }
  }

  state.companyFactsLoading = true;
  renderCompaniesView({ resetMatrixScroll });
  try {
    await loadCompanyFacts(sourceKey, norm, { signal: effectiveSignal, bypassCache });
  } catch (err) {
    if (isAbortError(err) || reqId !== state.factsSeq || state.selectedCompany !== sourceKey) return;
    state.companyFacts = null;
  } finally {
    if (reqId === state.factsSeq && state.selectedCompany === sourceKey) {
      state.companyFactsLoading = false;
      renderCompaniesView();
    }
  }
}

/* ==================== CONTEXTUAL DOCUMENT READER VIEW ==================== */
async function ensureCompanyDocsForSwitcher(sourceKey, reqId) {
  if (!sourceKey || state.companyDocsSourceKey === sourceKey) return;
  try {
    const data = await apiGet(`/api/documents?source_key=${encodeURIComponent(sourceKey)}&limit=100`);
    if (reqId !== state.openDocSeq || state.view !== "reader") return;
    state.companyDocs = data.documents || [];
    state.companyDocsSourceKey = sourceKey;
    const sel = document.getElementById("reader-doc-select");
    if (sel && state.docDetail?.document) {
      sel.innerHTML = renderDocSwitcherOptions(state.docDetail.document);
    }
  } catch {
    // Non-fatal: switcher keeps current document option.
  }
}

function renderDocSwitcherOptions(currentDoc) {
  const nonWebcast = (state.companyDocsSourceKey === currentDoc.source_key ? state.companyDocs : []).filter(
    (d) => d.form_family !== "webcast"
  );
  const hasCurrent = nonWebcast.some((d) => d.document_id === currentDoc.document_id);
  const items = hasCurrent ? nonWebcast : [currentDoc, ...nonWebcast];
  return items
    .map((d) => {
      const label = `${d.display_form_type || d.form_type} · ${d.filing_date || ""}${d.period_end ? ` (${d.period_end})` : ""}`;
      return `<option value="${esc(d.document_id)}" ${d.document_id === currentDoc.document_id ? "selected" : ""}>${esc(label)}</option>`;
    })
    .join("");
}

async function openDocument(documentId, { locator = "", query = "", replaceUrl = false } = {}) {
  abortCompanyRequests();
  const reqId = ++state.openDocSeq;
  state.view = "reader";
  state.docId = documentId;
  state.activeQuery = query || "";
  state.drawerOpen = false;
  state.diffData = null;
  state.diffLoading = false;
  syncNavTabs();

  const qs = query ? `?q=${encodeURIComponent(query)}` : "";
  const detail = await apiGet(`/api/documents/${encodeURIComponent(documentId)}${qs}`);
  if (reqId !== state.openDocSeq) return;
  state.docDetail = detail;
  state.selectedCompany = detail.document.source_key;
  state.unknownCompany = null;
  state.diffTargetId =
    detail.document.prev_document_id || detail.document.peer_documents?.[0]?.document_id || null;

  const isPdfRaw = (detail.document.source_mime || "").toLowerCase().includes("pdf");
  state.readerMode = detail.document.has_raw_artifact && isPdfRaw && !query ? "raw" : "structured";

  const chosenLoc = locator || chooseInitialSection(detail.outline || [], query);
  state.activeLocator = chosenLoc;
  updateUrl(replaceUrl);

  await loadActiveSection();
  if (reqId !== state.openDocSeq) return;
  renderReaderView();
  ensureCompanyDocsForSwitcher(detail.document.source_key, reqId);
}

async function loadActiveSection() {
  if (!state.docId) return;
  const qs = new URLSearchParams();
  if (state.activeLocator) qs.set("locator", state.activeLocator);
  if (state.activeQuery) qs.set("q", state.activeQuery);
  state.sectionData = await apiGet(`/api/documents/${encodeURIComponent(state.docId)}/section?${qs}`);
  state.activeLocator = state.sectionData.locator || state.activeLocator;
  state.hitIndex = -1;
}

async function loadDiff() {
  if (!state.docId || !state.diffTargetId) {
    state.diffData = null;
    return;
  }
  state.diffLoading = true;
  const qs = new URLSearchParams({
    locator: state.activeLocator || "",
    changes_only: state.diffChangesOnly ? "1" : "0",
  });
  try {
    state.diffData = await apiGet(
      `/api/documents/${encodeURIComponent(state.docId)}/diff/${encodeURIComponent(state.diffTargetId)}?${qs}`
    );
  } finally {
    state.diffLoading = false;
  }
}

async function loadCompanyFacts(
  sourceKey,
  periodicity = state.companyFactsPeriodicity,
  { signal, bypassCache = false } = {}
) {
  if (!sourceKey) return;
  const norm = normalizeFactsPeriodicity(periodicity);
  const data = await apiGetCached(companyFactsRequestUrl(sourceKey, norm), { signal, bypassCache });
  if (state.view === "companies" && state.selectedCompany !== sourceKey) return;
  state.companyFacts = data;
  state.companyFactsSourceKey = sourceKey;
  state.companyFactsPeriodicity = norm;
}

function updateHitCounterUi() {
  const el = document.getElementById("hit-counter");
  if (!el) return;
  const hits = document.querySelectorAll(".md-content mark.hit").length;
  if (state.hitIndex >= 0 && hits > 0) {
    el.textContent = `${state.hitIndex + 1}/${hits}`;
  } else {
    el.textContent = `${state.docDetail?.total_hits || 0} hits`;
  }
}

async function selectReaderSection(locator) {
  state.activeLocator = locator;
  state.readerMode = "structured";
  updateUrl(true);
  await loadActiveSection();
  if (state.drawerOpen && state.drawerTab === "redline" && state.diffTargetId) {
    await loadDiff();
  }
  renderReaderView();
  const body = document.querySelector(".reader-body");
  if (body) body.scrollTop = 0;
}

async function jumpHit(delta) {
  if (!state.docDetail) return;
  if (state.readerMode !== "structured") {
    state.readerMode = "structured";
    renderReaderView();
  }
  const hits = [...document.querySelectorAll(".md-content mark.hit")];
  if (hits.length) {
    const nextIdx = state.hitIndex === -1 ? (delta > 0 ? 0 : hits.length - 1) : state.hitIndex + delta;
    if (nextIdx >= 0 && nextIdx < hits.length) {
      hits.forEach((h) => h.classList.remove("current-hit"));
      state.hitIndex = nextIdx;
      const target = hits[state.hitIndex];
      target.classList.add("current-hit");
      target.scrollIntoView({ behavior: "smooth", block: "center" });
      updateHitCounterUi();
      return;
    }
  }

  // Step across sections that contain hits
  const outline = state.docDetail.outline || [];
  const hitSections = outline.filter((o) => Number(o.hit_count || 0) > 0);
  if (!hitSections.length) return;

  const curSecIdx = hitSections.findIndex((o) => o.locator === state.activeLocator);
  let targetSec;
  if (curSecIdx === -1) {
    targetSec = delta > 0 ? hitSections[0] : hitSections[hitSections.length - 1];
  } else {
    targetSec = hitSections[(curSecIdx + delta + hitSections.length) % hitSections.length];
  }

  if (targetSec.locator !== state.activeLocator) {
    await selectReaderSection(targetSec.locator);
  }
  const newHits = [...document.querySelectorAll(".md-content mark.hit")];
  if (!newHits.length) return;
  newHits.forEach((h) => h.classList.remove("current-hit"));
  state.hitIndex = delta > 0 ? 0 : newHits.length - 1;
  const target = newHits[state.hitIndex];
  target.classList.add("current-hit");
  target.scrollIntoView({ behavior: "smooth", block: "center" });
  updateHitCounterUi();
}

function renderReaderView() {
  syncNavTabs();
  const main = document.getElementById("main-content");
  if (!state.docDetail) {
    main.innerHTML = `<div class="empty-state">Select a filing from Companies or press <kbd class="kbd">⌘K</kbd> to search.</div>`;
    return;
  }
  const doc = state.docDetail.document;
  const outline = state.docDetail.outline || [];
  const sec = state.sectionData;
  const mime = (doc.source_mime || "").toLowerCase();
  const isPdfRaw = mime.includes("pdf");
  const isHtmlRaw = mime.includes("html");
  const inlineHtmlDisallowed = state.me?.allow_inline_html === false;
  const rawUrl = isPdfRaw
    ? buildPdfRawUrl(doc.document_id, state.activeLocator)
    : `/api/documents/${encodeURIComponent(doc.document_id)}/raw`;
  const pdfPageMatch = isPdfRaw ? /^page:(\d+)$/i.exec(String(state.activeLocator || "")) : null;
  const pdfPageLabel = pdfPageMatch ? `Open PDF p. ${pdfPageMatch[1]} ↗` : "Open PDF ↗";
  const safeSourceUrl = isSafeHttpsUrl(doc.source_url) ? doc.source_url : "";
  const activeComp = findCompany(doc.source_key);
  const canRedline = isComparableFamily(doc.form_family) && (doc.peer_documents || []).length > 0;
  const canXbrl = Boolean(activeComp?.has_company_facts);

  if (state.drawerOpen) {
    if (state.drawerTab === "redline" && !canRedline) {
      if (canXbrl) state.drawerTab = "xbrl";
      else state.drawerOpen = false;
    } else if (state.drawerTab === "xbrl" && !canXbrl) {
      if (canRedline) state.drawerTab = "redline";
      else state.drawerOpen = false;
    }
  }

  const drawerContent = !state.drawerOpen
    ? ""
    : state.drawerTab === "redline"
      ? renderRedlineDrawer(doc)
      : renderXbrlDrawer(
          state.companyFactsSourceKey === doc.source_key ? state.companyFacts : null,
          state.companyFactsLoading
        );

  const curOutlineIdx = outline.findIndex((o) => o.locator === state.activeLocator);
  const prevSection = curOutlineIdx > 0 ? outline[curOutlineIdx - 1] : null;
  const nextSection = curOutlineIdx >= 0 && curOutlineIdx < outline.length - 1 ? outline[curOutlineIdx + 1] : null;
  const secDisplayTitle =
    sec && sec.locator === "section:document" && (!sec.title || sec.title === "section:document")
      ? doc.title || "Cover page"
      : sec?.title || doc.title;

  let modeControlsHtml = "";
  if (doc.has_raw_artifact && isPdfRaw) {
    modeControlsHtml = `
      <div class="segmented" role="group" aria-label="Document view mode">
        <button type="button" class="seg-btn ${state.readerMode === "raw" ? "active" : ""}" data-mode="raw">Original PDF</button>
        <button type="button" class="seg-btn ${state.readerMode === "structured" ? "active" : ""}" data-mode="structured">Extracted Text</button>
      </div>
      <a href="${rawUrl}" target="_blank" rel="noopener noreferrer" class="btn btn-xs">${esc(pdfPageLabel)}</a>
    `;
  } else if (isHtmlRaw && inlineHtmlDisallowed) {
    modeControlsHtml = `
      ${safeSourceUrl ? `<a href="${esc(safeSourceUrl)}" target="_blank" rel="noopener noreferrer" class="btn btn-accent btn-xs">View at source ↗</a>` : ""}
      ${doc.has_raw_artifact ? `<a href="${rawUrl}" download class="btn btn-xs">Download HTML ↓</a>` : ""}
    `;
  } else if (doc.has_raw_artifact) {
    modeControlsHtml = `
      <div class="segmented" role="group" aria-label="Document view mode">
        <button type="button" class="seg-btn ${state.readerMode === "structured" ? "active" : ""}" data-mode="structured">Extracted Text</button>
        <button type="button" class="seg-btn ${state.readerMode === "raw" ? "active" : ""}" data-mode="raw">Original HTML</button>
      </div>
      ${safeSourceUrl ? `<a href="${esc(safeSourceUrl)}" target="_blank" rel="noopener noreferrer" class="btn btn-xs">View at source ↗</a>` : ""}
    `;
  } else if (safeSourceUrl) {
    modeControlsHtml = `<a href="${esc(safeSourceUrl)}" target="_blank" rel="noopener noreferrer" class="btn btn-xs">View at source ↗</a>`;
  }

  main.innerHTML = `
    <div class="reader-layout ${state.drawerOpen ? "drawer-open" : ""}">
      <aside class="pane pane-left">
        <div class="doc-meta-box">
          <div class="doc-ticker">
            <span>${esc(doc.ticker || doc.source_key)}</span>
            <span class="badge badge-blue">${esc(doc.display_form_type)}</span>
            <span class="badge badge-muted">${esc(doc.period_end || doc.filing_date)}</span>
          </div>
          <div class="doc-sub">Filed ${esc(doc.filing_date)} · ${esc(formatAdapterLabel(doc.adapter))} · ${outline.length} sections</div>
        </div>
        <div class="pane-search">
          <input id="in-doc-search" type="search" placeholder="Highlight in filing…" value="${esc(state.activeQuery)}" />
        </div>
        <div class="pane-header">
          <span class="pane-title">Outline</span>
          ${
            state.activeQuery
              ? `
            <div class="hit-stepper">
              <span class="hit-counter" id="hit-counter">${state.docDetail.total_hits} hits</span>
              <button type="button" class="btn btn-xs" id="hit-prev-btn" aria-label="Previous hit" title="Previous hit (p)">‹</button>
              <button type="button" class="btn btn-xs" id="hit-next-btn" aria-label="Next hit" title="Next hit (n)">›</button>
            </div>
          `
              : ""
          }
        </div>
        <div class="outline-list">
          ${outline
            .map(
              (o) => `
            <div class="outline-item ${o.locator === state.activeLocator ? "active" : ""}" data-select-loc="${esc(o.locator)}" title="${esc(formatOutlineTitle(o))}">
              <span class="outline-label">${esc(formatOutlineTitle(o))}</span>
              ${o.hit_count > 0 ? `<span class="badge badge-amber">${o.hit_count}</span>` : ""}
            </div>
          `
            )
            .join("")}
        </div>
      </aside>

      <section class="pane pane-center">
        <div class="reader-toolbar reader-header">
          <div class="reader-nav-group">
            <button type="button" class="btn btn-ghost btn-xs" id="reader-back-btn">← ${esc(doc.ticker || doc.company_name || doc.source_key)} / Filings</button>
            <select id="reader-doc-select" class="select-input reader-doc-select" aria-label="Switch filing">
              ${renderDocSwitcherOptions(doc)}
            </select>
          </div>
          <div class="toolbar-actions">
            ${modeControlsHtml}
            <button type="button" class="btn btn-xs" id="copy-citation-btn">Copy Citation</button>
            ${
              canRedline
                ? `<button type="button" class="btn btn-xs ${state.drawerOpen && state.drawerTab === "redline" ? "btn-accent" : ""}" id="toggle-redline-btn">YoY Redline</button>`
                : ""
            }
            ${
              canXbrl
                ? `<button type="button" class="btn btn-xs ${state.drawerOpen && state.drawerTab === "xbrl" ? "btn-accent" : ""}" id="toggle-xbrl-btn">XBRL Audit</button>`
                : ""
            }
          </div>
        </div>
        ${
          state.readerMode === "raw" && !(isHtmlRaw && inlineHtmlDisallowed)
            ? `
          <div class="raw-viewer-wrap">
            ${
              !isPdfRaw && (!isHtmlRaw || inlineHtmlDisallowed)
                ? `
              <div class="raw-notice">
                <span>${isHtmlRaw ? "Original HTML is download-only on this origin to isolate untrusted markup." : "Original file is download-only (not directly previewable inline)."}</span>
                <a href="${rawUrl}" download class="btn btn-xs">Download original ↓</a>
              </div>
              <div class="empty-state">Use Extracted Text to read inline, or download the original file above.</div>
            `
                : `<iframe class="raw-frame" ${isHtmlRaw ? 'sandbox=""' : ""} src="${rawUrl}" title="Original filing"></iframe>`
            }
          </div>
        `
            : `
          <div class="reader-body">
            <h1 class="reader-h1">${esc(secDisplayTitle)}</h1>
            <div class="cite-bar">
              <span>${esc(sec?.citation || "")}</span>
              ${sec?.ocr_used ? '<span class="badge badge-amber">OCR</span>' : ""}
            </div>
            <div class="md-content">${renderMarkdown(sec?.markdown || "", state.activeQuery, secDisplayTitle, { isPdfLayout: isPdfRaw })}</div>
            ${
              outline.length > 1
                ? `
              <div class="section-nav-footer">
                ${
                  prevSection
                    ? `<button type="button" class="btn" id="section-prev-btn" data-select-loc="${esc(prevSection.locator)}">← Previous section</button>`
                    : `<span></span>`
                }
                ${
                  nextSection
                    ? `<button type="button" class="btn" id="section-next-btn" data-select-loc="${esc(nextSection.locator)}">Next section →</button>`
                    : `<span></span>`
                }
              </div>
            `
                : ""
            }
          </div>
        `
        }
      </section>

      <aside class="pane pane-right" aria-label="Inspector drawer">
        <div class="drawer-tabs">
          <div class="drawer-tab-group">
            ${
              canRedline
                ? `<button type="button" class="drawer-tab ${state.drawerTab === "redline" ? "active" : ""}" data-drawer="redline">YoY Redline</button>`
                : ""
            }
            ${
              canXbrl
                ? `<button type="button" class="drawer-tab ${state.drawerTab === "xbrl" ? "active" : ""}" data-drawer="xbrl">XBRL Audit</button>`
                : ""
            }
          </div>
          <button type="button" class="btn btn-ghost btn-xs drawer-close-btn" id="close-drawer-btn" aria-label="Close inspector drawer">×</button>
        </div>
        <div class="drawer-body">${drawerContent}</div>
      </aside>
    </div>
  `;

  // Wire reader events
  document.getElementById("reader-back-btn")?.addEventListener("click", () => {
    state.companyTab = "filings";
    selectCompany(doc.source_key, { replaceUrl: false, keepFamily: true });
  });
  document.getElementById("reader-doc-select")?.addEventListener("change", (e) => {
    if (e.target.value && e.target.value !== state.docId) {
      openDocument(e.target.value);
    }
  });
  main.querySelectorAll("[data-select-loc]").forEach((el) => {
    el.addEventListener("click", () => selectReaderSection(el.dataset.selectLoc));
  });
  main.querySelectorAll("[data-mode]").forEach((el) => {
    el.addEventListener("click", () => {
      state.readerMode = el.dataset.mode;
      renderReaderView();
    });
  });

  const openOrToggleDrawer = async (tab) => {
    if (state.drawerOpen && state.drawerTab === tab) {
      state.drawerOpen = false;
      renderReaderView();
      return;
    }
    state.drawerOpen = true;
    state.drawerTab = tab;
    renderReaderView();
    if (tab === "redline" && state.diffTargetId && !state.diffData) {
      await loadDiff();
      renderReaderView();
    } else if (tab === "xbrl" && state.companyFactsSourceKey !== doc.source_key) {
      state.companyFactsLoading = true;
      renderReaderView();
      try {
        await loadCompanyFacts(doc.source_key);
      } finally {
        state.companyFactsLoading = false;
        renderReaderView();
      }
    }
  };

  document.getElementById("toggle-redline-btn")?.addEventListener("click", () => openOrToggleDrawer("redline"));
  document.getElementById("toggle-xbrl-btn")?.addEventListener("click", () => openOrToggleDrawer("xbrl"));
  document.getElementById("close-drawer-btn")?.addEventListener("click", () => {
    state.drawerOpen = false;
    renderReaderView();
  });
  main.querySelectorAll("[data-drawer]").forEach((el) => {
    el.addEventListener("click", async () => {
      const tab = el.dataset.drawer;
      state.drawerTab = tab;
      state.drawerOpen = true;
      renderReaderView();
      if (tab === "redline" && state.diffTargetId && !state.diffData) {
        await loadDiff();
        renderReaderView();
      } else if (tab === "xbrl" && state.companyFactsSourceKey !== doc.source_key) {
        state.companyFactsLoading = true;
        renderReaderView();
        try {
          await loadCompanyFacts(doc.source_key);
        } finally {
          state.companyFactsLoading = false;
          renderReaderView();
        }
      }
    });
  });

  document.getElementById("hit-prev-btn")?.addEventListener("click", () => jumpHit(-1));
  document.getElementById("hit-next-btn")?.addEventListener("click", () => jumpHit(1));

  document.getElementById("copy-citation-btn")?.addEventListener("click", async () => {
    const text = [sec?.citation, sec?.viewer_url || window.location.href].filter(Boolean).join(" ");
    await navigator.clipboard.writeText(text);
    showToast("Citation copied to clipboard");
  });
  main.querySelectorAll("[data-copy-table]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const tbl = document.getElementById(btn.dataset.copyTable);
      if (!tbl) return;
      const delim = btn.dataset.delim === "\t" ? "\t" : ",";
      await navigator.clipboard.writeText(tableToDelimited(tbl, delim));
      showToast(delim === "\t" ? "Table copied for Excel (TSV)" : "Table copied as CSV");
    });
  });
  const docSearch = document.getElementById("in-doc-search");
  docSearch?.addEventListener("keydown", async (e) => {
    if (e.key === "Enter") {
      await openDocument(state.docId, { locator: state.activeLocator, query: docSearch.value.trim() });
    }
  });
  document.getElementById("diff-peer-select")?.addEventListener("change", async (e) => {
    state.diffTargetId = e.target.value || null;
    await loadDiff();
    renderReaderView();
  });
  document.getElementById("diff-changes-only")?.addEventListener("change", async (e) => {
    state.diffChangesOnly = e.target.checked;
    await loadDiff();
    renderReaderView();
  });
  main.querySelectorAll("[data-jump-doc]").forEach((btn) => {
    btn.addEventListener("click", () =>
      openDocument(btn.dataset.jumpDoc, { locator: btn.dataset.jumpLocator || "" })
    );
  });
}

function renderRedlineDrawer(doc) {
  const peers = doc.peer_documents || [];
  if (!peers.length) {
    return `<div class="empty-state">No prior ${esc(doc.form_family.replace("_", " "))} filing available to diff.</div>`;
  }
  const controls = `
    <select id="diff-peer-select" class="select-input" aria-label="Compare against prior filing">
      ${!state.diffTargetId ? '<option value="" selected>Select filing to compare…</option>' : ""}
      ${peers
        .map(
          (p) =>
            `<option value="${esc(p.document_id)}" ${p.document_id === state.diffTargetId ? "selected" : ""}>vs ${esc(p.display_form_type)} (${esc(p.filing_date)})</option>`
        )
        .join("")}
    </select>
    <div class="diff-controls-row">
      <label class="diff-toggle">
        <input type="checkbox" id="diff-changes-only" ${state.diffChangesOnly ? "checked" : ""} />
        Changes only
      </label>
      ${
        state.diffData
          ? `<span><span class="badge badge-green">+${state.diffData.added_words}</span> <span class="badge badge-red">-${state.diffData.removed_words}</span></span>`
          : ""
      }
    </div>
  `;
  if (state.diffLoading) {
    return `${controls}<div class="empty-state">Computing redline…</div>`;
  }
  if (!state.diffData) {
    return `${controls}<div class="empty-state">Select a prior filing to compute word-level redline.</div>`;
  }
  if (!state.diffData.hunks.length) {
    return `${controls}<div class="empty-state">No textual differences in this section.</div>`;
  }
  const hunksHtml = state.diffData.hunks
    .map((h) => {
      const inner = h.spans
        .map((sp) => {
          const txt = esc(sp.text);
          if (sp.op === "insert") return `<span class="diff-ins">${txt}</span>`;
          if (sp.op === "delete") return `<span class="diff-del">${txt}</span>`;
          return txt;
        })
        .join("");
      return `<div class="diff-card">${inner}</div>`;
    })
    .join("");
  return controls + hunksHtml;
}

function renderXbrlDrawer(facts, loading = false) {
  if (loading) {
    return `<div class="empty-state">Loading XBRL facts…</div>`;
  }
  if (!facts || !facts.has_facts || !facts.rows?.length) {
    return `<div class="empty-state">No SEC XBRL companyfacts cached for this issuer.</div>`;
  }
  const latestPeriod = facts.periods[0];
  return `
    <div class="pane-title">${esc(facts.ticker)} · ${esc(latestPeriod)} (Click to open source)</div>
    <div class="xbrl-card">
      ${facts.rows
        .map((row) => {
          const cell = row.values[latestPeriod];
          if (!cell) return "";
          const formatted = formatNumber(cell.val, cell.unit);
          const action = cell.document_id
            ? `<button type="button" class="xbrl-link" data-jump-doc="${esc(cell.document_id)}">${esc(formatted)} ↗</button>`
            : `<span class="mono">${esc(formatted)}</span>`;
          return `
            <div class="xbrl-row">
              <div>
                <div>${esc(row.label)}</div>
                <div class="xbrl-sub">${esc(cell.form)} · ${esc(cell.end)}</div>
              </div>
              <div>${action}</div>
            </div>
          `;
        })
        .join("")}
    </div>
  `;
}

/* ==================== XBRL COMPARE VIEW ==================== */
async function loadXbrlView() {
  state.view = "xbrl";
  syncNavTabs();
  const xbrlCompanies = state.companies.filter((c) => c.has_company_facts);
  if (!state.selectedCompany || !xbrlCompanies.some((c) => c.source_key === state.selectedCompany)) {
    state.selectedCompany = xbrlCompanies[0]?.source_key || null;
  }
  updateUrl(true);
  if (state.selectedCompany) {
    await loadCompanyFacts(state.selectedCompany);
  }
  renderXbrlView(xbrlCompanies);
}

function renderXbrlView(xbrlCompanies) {
  const main = document.getElementById("main-content");
  const f = state.companyFacts;
  if (!xbrlCompanies.length) {
    main.innerHTML = `<div class="empty-state">No SEC XBRL companyfacts cached yet.</div>`;
    return;
  }
  const periods = f?.periods || [];
  const rows = f?.rows || [];
  main.innerHTML = `
    <div class="xbrl-page">
      <div class="matrix-head">
        <div>
          <h1 class="matrix-title">Standardized XBRL Financials</h1>
          <div class="doc-sub">Annual US-GAAP / IFRS facts from SEC companyfacts · Click any figure to open its source filing</div>
        </div>
        <div class="toolbar-actions">
          <select id="xbrl-company-select" class="select-input xbrl-select">
            ${xbrlCompanies
              .map(
                (c) =>
                  `<option value="${esc(c.source_key)}" ${c.source_key === state.selectedCompany ? "selected" : ""}>${esc(c.ticker)} — ${esc(c.name)}</option>`
              )
              .join("")}
          </select>
          <button type="button" class="btn" id="xbrl-copy-csv">Copy CSV</button>
          <button type="button" class="btn" id="xbrl-copy-tsv">Copy Excel</button>
        </div>
      </div>
      ${
        rows.length
          ? `
        <div class="table-card">
          <div class="table-scroll">
            <table class="fin-table" id="xbrl-main-table">
              <thead>
                <tr><th>Metric</th>${periods.map((p) => `<th>${esc(p)}</th>`).join("")}</tr>
              </thead>
              <tbody>
                ${rows
                  .map(
                    (r) => `
                  <tr>
                    <td><strong>${esc(r.label)}</strong><div class="xbrl-sub">${esc(r.concept || "")}</div></td>
                    ${periods
                      .map((p) => {
                        const cell = r.values[p];
                        if (!cell) return `<td>—</td>`;
                        const txt = formatNumber(cell.val, cell.unit);
                        return cell.document_id
                          ? `<td><button type="button" class="xbrl-link" data-jump-doc="${esc(cell.document_id)}">${esc(txt)} ↗</button></td>`
                          : `<td>${esc(txt)}</td>`;
                      })
                      .join("")}
                  </tr>
                `
                  )
                  .join("")}
              </tbody>
            </table>
          </div>
        </div>
      `
          : `<div class="empty-state">No standardized annual facts found for this issuer.</div>`
      }
    </div>
  `;

  document.getElementById("xbrl-company-select")?.addEventListener("change", async (e) => {
    state.selectedCompany = e.target.value;
    await loadXbrlView();
  });
  document.getElementById("xbrl-copy-csv")?.addEventListener("click", async () => {
    const tbl = document.getElementById("xbrl-main-table");
    if (tbl) {
      await navigator.clipboard.writeText(tableToDelimited(tbl, ","));
      showToast("XBRL table copied as CSV");
    }
  });
  document.getElementById("xbrl-copy-tsv")?.addEventListener("click", async () => {
    const tbl = document.getElementById("xbrl-main-table");
    if (tbl) {
      await navigator.clipboard.writeText(tableToDelimited(tbl, "\t"));
      showToast("XBRL table copied for Excel");
    }
  });
  main.querySelectorAll("[data-jump-doc]").forEach((btn) => {
    btn.addEventListener("click", () =>
      openDocument(btn.dataset.jumpDoc, { locator: btn.dataset.jumpLocator || "" })
    );
  });
}

/* ==================== GLOBAL CMD+K PALETTE ==================== */
function openCmdPalette() {
  state.cmdOpen = true;
  document.getElementById("cmd-backdrop")?.classList.remove("hidden");
  const inp = document.getElementById("cmd-input");
  if (!inp) return;
  inp.value = state.activeQuery || "";
  inp.focus();
  inp.select();
  runCmdSearch();
}

function closeCmdPalette() {
  state.cmdOpen = false;
  document.getElementById("cmd-backdrop")?.classList.add("hidden");
}

async function runCmdSearch() {
  const reqId = ++state.cmdSearchSeq;
  const q = document.getElementById("cmd-input").value.trim();
  const compFilter = document.getElementById("cmd-company-filter").value;
  const famFilter = document.getElementById("cmd-family-filter").value;
  const resultsEl = document.getElementById("cmd-results");

  if (!q) {
    state.cmdItems = state.companies.slice(0, 15).map((c) => ({
      kind: "company",
      source_key: c.source_key,
      title: `${c.ticker || c.source_key} — ${c.name}`,
      meta: `${c.document_count} filings`,
    }));
    state.cmdSelected = 0;
    renderCmdResults();
    return;
  }

  resultsEl.innerHTML = `<div class="loading-state cmd-status">Searching filings…</div>`;
  const qs = new URLSearchParams({ q, limit: "25" });
  if (compFilter) qs.set("source_key", compFilter);
  if (famFilter) qs.set("form_family", famFilter);
  try {
    const data = await apiGet(`/api/search?${qs}`);
    if (reqId !== state.cmdSearchSeq) return;
    const compMatches = [...state.companies, ...state.peers]
      .filter(
        (c) =>
          c.name.toLowerCase().includes(q.toLowerCase()) ||
          c.ticker.toLowerCase().includes(q.toLowerCase())
      )
      .slice(0, 3)
      .map((c) => ({
        kind: "company",
        source_key: c.source_key,
        title: `${c.ticker || c.source_key} — ${c.name}`,
        meta: `Jump to ${c.is_peer ? "peer" : "company"} · ${c.document_count} filings`,
      }));
    const docMatches = (data.results || []).map((r) => ({
      kind: "hit",
      document_id: r.document_id,
      locator: r.locator,
      query: q,
      source_key: r.source_key,
      form: r.display_form_type || r.form_type,
      date: r.filing_date,
      snippet: r.snippet,
    }));
    state.cmdItems = [...compMatches, ...docMatches];
    state.cmdSelected = 0;
    renderCmdResults();
  } catch (err) {
    resultsEl.innerHTML = `<div class="empty-state">Search error: ${esc(err.message)}</div>`;
  }
}

function renderCmdResults() {
  const el = document.getElementById("cmd-results");
  if (!state.cmdItems.length) {
    el.innerHTML = `<div class="empty-state cmd-status">No matching filings or companies.</div>`;
    return;
  }
  el.innerHTML = state.cmdItems
    .map((item, idx) => {
      const sel = idx === state.cmdSelected ? "selected" : "";
      if (item.kind === "company") {
        return `
          <div class="cmd-item ${sel}" data-cmd-idx="${idx}">
            <div class="cmd-item-head"><span class="badge badge-blue">COMPANY</span> ${esc(item.title)}</div>
            <div class="cmd-item-snippet">${esc(item.meta)}</div>
          </div>
        `;
      }
      return `
        <div class="cmd-item ${sel}" data-cmd-idx="${idx}">
          <div class="cmd-item-head">
            <span class="badge badge-amber">${esc(item.source_key)}</span>
            <span class="badge badge-blue">${esc(item.form)}</span>
            <span class="mono cmd-item-meta">${esc(item.date)} · ${esc(item.locator)}</span>
          </div>
          <div class="cmd-item-snippet">${highlightRaw(item.snippet, item.query)}</div>
        </div>
      `;
    })
    .join("");

  el.querySelectorAll("[data-cmd-idx]").forEach((row) => {
    row.addEventListener("click", () => activateCmdItem(Number(row.dataset.cmdIdx)));
  });
}

async function activateCmdItem(idx) {
  const item = state.cmdItems[idx];
  if (!item) return;
  closeCmdPalette();
  if (item.kind === "company") {
    state.view = "companies";
    state.companyTab = "filings";
    await selectCompany(item.source_key, { replaceUrl: false });
  } else {
    await openDocument(item.document_id, { locator: item.locator, query: item.query });
  }
}

/* ==================== BOOTSTRAP ==================== */
async function routeFromLocation({ replaceUrl = true } = {}) {
  const pathMatch = /^\/d\/([^/]+)$/.exec(window.location.pathname);
  const params = new URLSearchParams(window.location.search);
  if (pathMatch) {
    await openDocument(decodeURIComponent(pathMatch[1]), {
      locator: params.get("loc") || "",
      query: params.get("q") || "",
      replaceUrl,
    });
  } else if (params.get("view") === "xbrl") {
    state.selectedCompany = params.get("company") || null;
    await loadXbrlView();
  } else if (params.get("view") === "bank-comps") {
    await loadBankComps({ replaceUrl });
  } else {
    state.view = "companies";
    const rawTabParam = params.get("tab") || "";
    state.companyTab = normalizeCompanyTab(rawTabParam);
    const familyParam = params.get("family") || "";
    const companyParam = params.get("company");
    if (companyParam) {
      const exists = Boolean(findCompany(companyParam));
      if (!exists) {
        state.selectedCompany = null;
        state.unknownCompany = companyParam;
        state.companyDocs = [];
        state.companyDocsSourceKey = null;
        state.companyDocsError = null;
        state.familyFilter = "";
        updateUrl(replaceUrl);
        renderCompaniesView();
        return;
      }
      state.familyFilter = familyParam;
      await selectCompany(companyParam, {
        replaceUrl,
        keepFamily: true,
        explicitTab: rawTabParam,
      });
      const proofParam = parseProofParam(params.get("proof"));
      if (proofParam && state.companyTab === "financials") {
        let hydratedTarget = null;
        const buttons = Array.from(document.querySelectorAll("button[data-proof-cell]"));
        const matchBtn =
          (proofParam.rowKey
            ? buttons.find(
                (b) =>
                  (b.dataset.proofRow === proofParam.rowKey ||
                    b.dataset.proofConcept === proofParam.rowKey) &&
                  (!proofParam.period || b.dataset.proofPeriod === proofParam.period)
              )
            : null) ||
          (!proofParam.rowKey && proofParam.documentId
            ? buttons.find(
                (b) =>
                  b.dataset.jumpDoc === proofParam.documentId &&
                  (!proofParam.period || b.dataset.proofPeriod === proofParam.period)
              )
            : null);
        if (matchBtn) {
          hydratedTarget = extractProofTargetFromButton(matchBtn);
        } else {
          const fallbackConcept = proofParam.rowKey && proofParam.rowKey.includes(":") ? proofParam.rowKey : "";
          const fallbackLabel = fallbackConcept
            ? fallbackConcept.split(":").pop().replace(/([a-z0-9])([A-Z])/g, "$1 $2")
            : proofParam.rowKey;
          hydratedTarget = {
            documentId: proofParam.documentId,
            locator: proofParam.locator,
            rowKey: proofParam.rowKey,
            concept: fallbackConcept,
            period: proofParam.period,
            label: fallbackLabel,
            cellId: proofParam.rowKey && proofParam.period ? `ar:${proofParam.rowKey}:${proofParam.period}` : "",
          };
        }
        await openSourceProof(hydratedTarget, { replaceUrl: true });
      }
    } else {
      state.familyFilter = familyParam;
      await loadLatestFeed({ replaceUrl, keepFamily: true });
    }
  }
}

async function init() {
  try {
    const [me, compData] = await Promise.all([apiGet("/api/me"), apiGet("/api/companies")]);
    state.me = me;
    state.companies = compData.companies || [];
    state.peers = compData.peers || [];
    SPA_BASE = resolveSpaBase(
      me.spa_base || document.documentElement?.dataset?.spaBase,
      window.location.pathname
    );

    const coverageBadge = document.getElementById("coverage-badge");
    if (coverageBadge) {
      coverageBadge.textContent = formatCompanyCoverage(state.companies).label;
    }
    const accountLabel = (me.suite && me.suite.account) || me.person_id || me.name || "";
    const userLabelEl = document.getElementById("user-label");
    if (userLabelEl) userLabelEl.textContent = accountLabel;
    const avatarEl = document.getElementById("user-avatar");
    if (avatarEl) avatarEl.textContent = accountLabel.trim() ? accountLabel.trim()[0] : "";
    renderSuiteSwitcher(me.suite);
    if (me.has_logout) {
      document.getElementById("logout-form")?.classList.remove("hidden");
    }

    const compSel = document.getElementById("cmd-company-filter");
    if (compSel) {
      [...state.companies, ...state.peers].forEach((c) => {
        const opt = document.createElement("option");
        opt.value = c.source_key;
        opt.textContent = `${c.ticker || c.source_key} — ${c.name}${c.is_peer ? " (peer)" : ""}`;
        compSel.appendChild(opt);
      });
    }

    await routeFromLocation({ replaceUrl: true });
    const initParams = new URLSearchParams(window.location.search);
    if (initParams.get("search") === "1") {
      initParams.delete("search");
      const cleanQs = initParams.toString();
      window.history.replaceState({}, "", `${window.location.pathname}${cleanQs ? `?${cleanQs}` : ""}`);
      openCmdPalette();
    }
  } catch (err) {
    const main = document.getElementById("main-content");
    if (main) {
      main.innerHTML = `<div class="empty-state">Failed to load workspace: ${esc(err.message)}</div>`;
    }
  }
}

if (typeof document !== "undefined" && typeof window !== "undefined") {
  window.addEventListener("popstate", () => {
    routeFromLocation({ replaceUrl: true }).catch(() => {});
  });

  // Global listeners
  document.getElementById("cmd-trigger")?.addEventListener("click", openCmdPalette);
  document.getElementById("cmd-backdrop")?.addEventListener("click", (e) => {
    if (e.target.id === "cmd-backdrop") closeCmdPalette();
  });
  document.getElementById("cmd-input")?.addEventListener("input", () => {
    clearTimeout(state.cmdTimer);
    state.cmdTimer = setTimeout(runCmdSearch, 140);
  });
  document.getElementById("cmd-company-filter")?.addEventListener("change", runCmdSearch);
  document.getElementById("cmd-family-filter")?.addEventListener("change", runCmdSearch);

  document.querySelectorAll("button.nav-tab[data-view]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const target = btn.dataset.view;
      if (target === "companies") {
        state.view = "companies";
        if (state.selectedCompany) await selectCompany(state.selectedCompany, { replaceUrl: false, keepFamily: true });
        else await loadLatestFeed({ replaceUrl: false, keepFamily: true });
      } else if (target === "reader") {
        state.view = "reader";
        renderReaderView();
      } else if (target === "xbrl") {
        await loadXbrlView();
      }
    });
  });

  document.addEventListener("click", (e) => {
    const switcher = document.getElementById("suite-switch");
    if (switcher && switcher.open && !switcher.contains(e.target)) {
      switcher.open = false;
    }
  });

  document.addEventListener("keydown", (e) => {
    const switcher = document.getElementById("suite-switch");
    if (e.key === "Escape" && switcher && switcher.open) {
      e.preventDefault();
      switcher.open = false;
      switcher.querySelector("summary")?.focus();
      return;
    }
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
      e.preventDefault();
      if (state.cmdOpen) closeCmdPalette();
      else openCmdPalette();
      return;
    }
    if (state.cmdOpen) {
      if (e.key === "Escape") {
        closeCmdPalette();
      } else if (e.key === "ArrowDown") {
        e.preventDefault();
        state.cmdSelected = Math.min(state.cmdSelected + 1, Math.max(0, state.cmdItems.length - 1));
        renderCmdResults();
      } else if (e.key === "ArrowUp") {
        e.preventDefault();
        state.cmdSelected = Math.max(state.cmdSelected - 1, 0);
        renderCmdResults();
      } else if (e.key === "Enter") {
        e.preventDefault();
        activateCmdItem(state.cmdSelected);
      }
      return;
    }
    const tag = (document.activeElement?.tagName || "").toLowerCase();
    if (tag === "input" || tag === "textarea" || tag === "select") return;
    if (e.key === "Escape" && state.view === "companies" && state.proofOpen) {
      e.preventDefault();
      closeSourceProof({ replaceUrl: true });
      return;
    }
    if (e.key === "/") {
      e.preventDefault();
      openCmdPalette();
    } else if (state.view === "reader" && e.key === "n") {
      jumpHit(1);
    } else if (state.view === "reader" && e.key === "p") {
      jumpHit(-1);
    }
  });

  init();
}
