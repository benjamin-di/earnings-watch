"""Headline figures from the interim statements of foreign issuers (6-K tables).

Foreign issuers tag only their annual reports, so their quarters exist only as printed tables.
This reader takes about ten lines and prefers a gap to a wrong figure:

- a value belongs to the column it is printed in, and that column needs one full date and, for
  flows, one period length;
- the table names exactly one currency and one unit;
- the statement must satisfy its own arithmetic, and the balance sheet must repeat the year end
  the issuer has tagged, in the same currency;
- the values are never combined with other documents (`source_method` `html_interim`).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any

from filings_library.models import CompanyTarget
from filings_library.periods import iso_date_to_fiscal_period
from filings_library.printed_numbers import parse_printed_number

if TYPE_CHECKING:
    from filings_library.store import FilingsStore

SOURCE_METHOD = "html_interim"
INTERIM_READER_VERSION = "interim-2"

_KINDS = (
    ("bs", re.compile(r"balance\s+sheets?|statements?\s+of\s+financial\s+position", re.I)),
    (
        "pnl",
        re.compile(
            r"(?:income\s+statements?|statements?\s+of\s+(?:operations|income|profit\s+(?:or|and)\s+loss))",
            re.I,
        ),
    ),
    ("cf", re.compile(r"statements?\s+of\s+cash\s+flows?", re.I)),
)
_TITLE_RE = re.compile(
    r"^(?:(?:unaudited|interim|condensed|consolidated|group)\s+){1,5}"
    r"(?:balance\s+sheets?|income\s+statements?|statements?\s+of\b)",
    re.I,
)
_OTHER_SCOPE_RE = re.compile(
    r"\b(?:parent|company[\s-]only|separate|segment|pro[\s-]?forma|reconciliation|comprehensive|"
    r"changes\s+in\s+equity|supplement\w*)\b",
    re.I,
)
_NOT_REPORTED_RE = re.compile(
    r"\b(?:pro[\s-]?forma|adjusted|non[\s-](?:gaap|ifrs)|recast|constant)\b", re.I
)
_CONSOLIDATED_SCOPE_RE = re.compile(r"\b(?:consolidated|group)\b", re.I)
_ENTITY_SCOPE_RE = re.compile(
    r"\b(?:bank[\s-]only|standalone|stand[\s-]alone|unconsolidated|sub[\s-]?group|"
    r"subsidiary|statutory\s+bank|solo)\b",
    re.I,
)
_EQUITY_BS_LABELS: tuple[tuple[str, str], ...] = (
    ("total_assets", r"total\s+assets"),
    ("total_liabilities", r"total\s+liabilities"),
    (
        "total_liabilities_and_equity",
        r"total\s+liabilities\s+and\s+(?:(?:shareholders['’]?|stockholders['’]?)\s+)?equity",
    ),
    (
        "parent_equity",
        r"(?:total\s+)?(?:(?:shareholders['’]?|stockholders['’]?)\s+)?equity\s+attributable\s+to\s+"
        r"(?:(?:the\s+)?(?:equity\s+holders|shareholders|stockholders|owners)\s+of\s+"
        r"(?:the\s+)?(?:parent(?:\s+company)?|company|bank|group)|(?:the\s+)?parent(?:\s+company)?)",
    ),
    ("nci", r"(?:equity\s+attributable\s+to\s+)?(?:non[\s-]?controlling|minority)\s+interests?"),
    (
        "at1_equity",
        r"(?:other\s+equity\s+instruments?|additional\s+tier\s+1(?:\s+(?:capital|instruments?|notes?|securities))?|"
        r"at1(?:\s+(?:capital|instruments?|notes?|securities))?|"
        r"perpetual\s+(?:subordinated\s+)?(?:notes?|bonds?|capital\s+securities)|"
        r"hybrid\s+capital(?:\s+instruments?)?|preferred\s+(?:stock|shares)|preference\s+shares)",
    ),
    ("total_shareholders_equity", r"total\s+(?:shareholders['’]?|stockholders['’]?)\s+equity"),
    ("total_equity", r"total\s+(?:group\s+)?equity"),
    ("goodwill", r"goodwill"),
    ("other_intangibles", r"(?:other\s+)?intangible\s+assets(?:\s*,?\s*net)?"),
    (
        "_combined_intangibles",
        r"goodwill\s+and\s+(?:other\s+)?intangible\s+assets(?:\s*,?\s*net)?|"
        r"(?:other\s+)?intangible\s+assets\s+and\s+goodwill(?:\s*,?\s*net)?",
    ),
)
_EQUITY_BS_MATCHERS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (key, re.compile(rf"(?:{pattern})\s*(?:\(\d\)|\d)?:?\Z", re.I))
    for key, pattern in _EQUITY_BS_LABELS
)
_LABELS: Mapping[str, tuple[tuple[str, str], ...]] = {
    "pnl": (
        ("revenue", r"(?:total\s+)?(?:net\s+)?revenues?|turnover"),
        (
            "cost_of_revenue",
            r"(?:total\s+)?cost\s+of\s+(?:sales|revenues?|goods\s+sold)|direct\s+costs",
        ),
        ("gross_profit", r"gross\s+(?:profit|loss)(?:\s*/?\s*\(loss\))?"),
        (
            "operating_income",
            r"(?:operating\s+(?:profit|income|loss)|(?:profit|loss|income)\s+from\s+operations)"
            r"(?:\s*\((?:loss|profit)\))?",
        ),
        (
            "pretax_income",
            r"(?:profit|loss|income)(?:\s*/?\s*\((?:loss|profit)\))?\s+before\s+(?:income\s+)?tax(?:es|ation)?",
        ),
        (
            "_tax",
            r"income\s+tax(?:es)?(?:\s+(?:expense|credit|benefit|\(?expense\)?.{0,24}))?|taxation",
        ),
        (
            "_continuing",
            r"(?:profit|loss)(?:\s*/?\s*\((?:loss|profit)\))?\s+from\s+continuing\s+operations",
        ),
        (
            "net_income",
            r"net\s+(?:income|profit|loss)(?:\s*\((?:loss|income)\))?(?:\s+for\s+the\s+(?:period|quarter))?"
            r"|(?:profit|loss)(?:\s*/?\s*\((?:loss|profit)\))?\s+for\s+the\s+(?:period|quarter)",
        ),
        (
            "eps_basic",
            r"(?:earnings|loss|\(loss\)).{0,20}\s+per\s+(?:ordinary\s+)?share\s*[–—-]\s*basic",
        ),
        (
            "eps_diluted",
            r"(?:earnings|loss|\(loss\)).{0,20}\s+per\s+(?:ordinary\s+)?share\s*[–—-]\s*diluted",
        ),
    ),
    "bs": (
        ("total_assets", r"total\s+assets"),
        ("total_liabilities", r"total\s+liabilities"),
        ("stockholders_equity", r"total\s+(?:shareholders['’]?\s+|stockholders['’]?\s+)?equity"),
        ("cash", r"cash\s+and\s+cash\s+equivalents"),
    ),
    "cf": (
        (
            "operating_cash_flow",
            r"net\s+cash\s+(?:flows?\s+)?(?:generated\s+from|provided\s+by|from|used\s+in|\(used\s+in\)|"
            r"\s|/|\(|\)|or){1,9}operating\s+activities",
        ),
    ),
}
_MATCHERS = {
    kind: tuple(
        (key, re.compile(rf"(?:{pattern})\s*(?:\(\d\)|\d)?:?\Z", re.I)) for key, pattern in rows
    )
    for kind, rows in _LABELS.items()
}
_CURRENCIES = (
    ("BRL", r"R\$|\breais\b|\bBRL\b"),
    ("HKD", r"HK\$|hong\s+kong\s+dollars?|\bHKD\b"),
    ("USD", r"US\$|U\.?S\.?\s+dollars?|\bUSD\b"),
    ("GBP", r"£|\bGBP\b|pounds?\s+sterling"),
    ("EUR", r"€|\bEUR\b|\beuros?\b"),
    ("CNY", r"\bRMB\b|\bCNY\b|renminbi"),
    ("KRW", r"₩|\bKRW\b|korean\s+won"),
    ("JPY", r"\bJPY\b|japanese\s+yen"),
)
_FOREIGN_SIGN_RE = re.compile(r"R\$|HK\$|A\$|C\$|S\$|£|€|¥|₩")
_MONTHS = {
    name: number
    for number, names in enumerate(
        (
            ("january", "jan"),
            ("february", "feb"),
            ("march", "mar"),
            ("april", "apr"),
            ("may",),
            ("june", "jun"),
            ("july", "jul"),
            ("august", "aug"),
            ("september", "sept", "sep"),
            ("october", "oct"),
            ("november", "nov"),
            ("december", "dec"),
        ),
        start=1,
    )
    for name in names
}
_MONTH = "(" + "|".join(sorted(_MONTHS, key=len, reverse=True)) + r")\.?"
_DATE_PARTS = (
    re.compile(rf"\b{_MONTH}\s+(\d{{1,2}})\b", re.I),
    re.compile(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?[\s-]+{_MONTH}\b", re.I),
)
_NUMERIC_DATE_RE = re.compile(r"\b(\d{1,2})/(\d{1,2})/(20\d{2})\b")
_ISO_DATE_RE = re.compile(r"\b(20\d{2})-(0[1-9]|1[0-2])-([0-3]\d)\b")
_YEAR_RE = re.compile(r"\b20\d{2}\b")
_COUNT_RE = re.compile(
    r"\b(three|six|nine|twelve|3|6|9|12)(?=[\s-]+(?:month|and\b|or\b|,))|\b(half|quarter|year)\b",
    re.I,
)
_COUNTS = {"three": 3, "six": 6, "nine": 9, "twelve": 12, "half": 6, "quarter": 3, "year": 12}


@dataclass(frozen=True)
class Column:
    index: int
    end: str
    duration: str


@dataclass
class Statement:
    kind: str
    currency: str
    columns: tuple[Column, ...]
    values: dict[tuple[str, Column], float] = field(default_factory=dict)


def _one_currency(caption: str) -> str | None:
    found = {code for code, pattern in _CURRENCIES if re.search(pattern, caption, re.I)}
    return found.pop() if len(found) == 1 else None


def _one_unit(caption: str) -> float | None:
    """The unit of the amounts; what is said about shares or per-share data does not count."""
    text = re.sub(r"\bexcept\b[^)|]*", " ", caption, flags=re.I)
    text = re.sub(r"\bin\s+(?:thousands|millions)\s+of\s+shares\b", " ", text, flags=re.I)
    thousands = bool(re.search(r"\bthousands?\b|['’]000", text, re.I))
    millions = bool(re.search(r"\bmillions?\b|[£€$]\s?(?:m|mn)\b", text, re.I))
    return None if thousands == millions else (1e3 if thousands else 1e6)


def _column_end(text: str) -> str | None:
    iso = _ISO_DATE_RE.findall(text)
    numeric = _NUMERIC_DATE_RE.findall(text)
    if iso and numeric:
        return None
    if iso:
        if len(iso) != 1:
            return None
        year, month, day = (int(part) for part in iso[0])
    elif numeric:
        if len(numeric) != 1:
            return None
        first, second, year = (int(part) for part in numeric[0])
        month, day = min(first, second), max(first, second)
    else:
        years = set(_YEAR_RE.findall(text))
        parts = {(_MONTHS[m.lower()], int(d)) for m, d in _DATE_PARTS[0].findall(text)}
        parts |= {(_MONTHS[m.lower()], int(d)) for d, m in _DATE_PARTS[1].findall(text)}
        if len(years) != 1 or len(parts) != 1:
            return None
        year, (month, day) = int(years.pop()), parts.pop()
    try:
        end = date(year, month, day)
    except ValueError:
        return None
    # Statements close at the end of a month; anything else is another kind of date.
    return end.isoformat() if (end + timedelta(days=4)).month != month else None


def _one_duration(text: str) -> str | None:
    counts = set()
    for number, word in _COUNT_RE.findall(text):
        key = (number or word).lower()
        counts.add(int(key) if key.isdigit() else _COUNTS[key])
    return f"{counts.pop()}M" if len(counts) == 1 else None


def _columns(title: str, header: Sequence[Sequence[str]], kind: str) -> tuple[Column, ...] | None:
    width = max(len(row) for row in header)
    above: list[list[str]] = [[] for _ in range(width)]
    own: list[list[str]] = [[] for _ in range(width)]
    for row in header:
        active = ""
        for index in range(1, width):
            cell = row[index].strip() if index < len(row) else ""
            active = cell or active
            if active:
                above[index].append(active)
            if cell:
                own[index].append(cell)
    side = " ".join(row[0] for row in header if row)
    columns: list[Column] = []
    for index in range(1, width):
        text = " ".join(above[index])
        if not any(_YEAR_RE.search(cell) for cell in own[index]):
            continue
        if _NOT_REPORTED_RE.search(text):
            return None
        end = _column_end(text)
        duration: str | None = "instant"
        if kind != "bs":
            duration = _one_duration(text) or _one_duration(f"{side} {title}")
        if end is None or duration is None:
            return None
        columns.append(Column(index, end, duration))
    if len(columns) < 2 or len({(c.end, c.duration) for c in columns}) != len(columns):
        return None
    return tuple(columns)


def _row_values(
    cells: Sequence[str], columns: Sequence[Column], taken: set[int]
) -> dict[Column, str] | None:
    """Give every printed number to its own column, or refuse the row.

    Cells that carry their currency sign may be printed one place to the right; then the whole
    row is, and every column must be filled.
    Cells under another heading, such as a note reference or a change, are never values.
    """
    printed = {
        index: cell.strip()
        for index, cell in enumerate(cells)
        if index and index not in taken and re.search(r"\d", cell)
    }
    exact = {c.index: c for c in columns}
    if printed.keys() <= exact.keys():
        return {exact[i]: text for i, text in printed.items()}
    signed = all(re.match(r"\(?(?:US)?[$£€]", text) for text in printed.values())
    if signed and {i - 1 for i in printed} == exact.keys():
        return {exact[i - 1]: text for i, text in printed.items()}
    return None


def _cells(line: str) -> list[str]:
    return [cell.strip() for cell in line.strip().strip("|").split("|")]


def _read_table(title: str, caption: str, lines: Sequence[str], kind: str) -> Statement | None:
    rows = [_cells(line) for line in lines]
    rows = [r for r in rows if not all(re.fullmatch(r":?-*:?", c) for c in r)]
    header: list[list[str]] = []
    for row in rows[:6]:
        label = row[0].strip()
        if label and not label.startswith("(") and any(re.search(r"\d", c) for c in row[1:]):
            if not any(
                _YEAR_RE.fullmatch(c.strip()) or _NUMERIC_DATE_RE.search(c) for c in row[1:]
            ):
                break
        if label and not any(c.strip() for c in row[1:]) and header:
            break
        header.append(row)
    if not header:
        return None
    stated = " ".join([title, caption, *(" ".join(r) for r in header)])
    scope = re.sub(r"and\s+other\s+comprehensive\s+(?:income|loss)", "", stated, flags=re.I)
    if _OTHER_SCOPE_RE.search(scope) or _NOT_REPORTED_RE.search(stated):
        return None
    if re.search(r"\b(?:billions?|cents?|pence)\b", stated, re.I):
        return None  # Units this reader does not convert.
    currency, unit = _one_currency(stated), _one_unit(stated)
    columns = _columns(f"{title} {caption}", header, kind)
    if currency is None or unit is None or columns is None:
        return None
    body = rows[len(header) :]
    signs = set(_FOREIGN_SIGN_RE.findall(" ".join(" ".join(r[1:]) for r in body)))
    if any(_one_currency(sign) != currency for sign in signs):
        return None
    dated = {c.index for c in columns}
    # Whatever has a heading of its own but no date is a reference, a change or a comment.
    taken = {
        index
        for row in header
        for index, cell in enumerate(row)
        if cell.strip() and index not in dated
    }
    statement = Statement(kind, currency, columns)
    done: set[str] = set()
    for row in body:
        label = re.sub(r"\s+", " ", row[0]).strip()
        key = next((k for k, pattern in _MATCHERS[kind] if pattern.fullmatch(label)), None)
        if key is None or key in done:
            continue
        printed = _row_values(row, columns, taken)
        if printed is None:
            continue
        done.add(key)
        for column, text in printed.items():
            number = parse_printed_number(re.sub(r"(?:US)?\$|£|€", "", text).strip())
            if number is None or number.percent:
                continue
            scale = 1.0 if key.startswith("eps_") else unit
            statement.values[(key, column)] = round(number.preferred_reading * scale, 6)
    return statement if statement.values else None


def _close(a: float, b: float) -> bool:
    return abs(a - b) <= max(0.002 * max(abs(a), abs(b)), 2.0)


def _income_adds_up(statement: Statement) -> bool:
    """Every column satisfies an identity of the income statement, and none contradicts one."""
    for column in statement.columns:
        get = {k: v for (k, c), v in statement.values.items() if c == column}
        checks = []
        if {"revenue", "cost_of_revenue", "gross_profit"} <= get.keys():
            checks.append(_close(get["revenue"] - abs(get["cost_of_revenue"]), get["gross_profit"]))
        after_tax = get.get("_continuing", get.get("net_income"))
        if after_tax is not None and {"pretax_income", "_tax"} <= get.keys():
            checks.append(_close(abs(after_tax - get["pretax_income"]), abs(get["_tax"])))
        if not checks or not all(checks):
            return False
    return True


def _tables(text: str) -> Iterable[tuple[str, str, list[str], str]]:
    """Statement title, the lines up to its table, the table, and its kind."""
    lines = [line.strip() for line in text.split("\n")]
    index = 0
    while index < len(lines):
        title = lines[index]
        kind = next((k for k, p in _KINDS if p.search(title)), None)
        if title.startswith("|") or kind is None or not _TITLE_RE.match(title) or len(title) > 240:
            index += 1
            continue
        cursor = index + 1
        caption: list[str] = []
        while cursor < len(lines) and not lines[cursor].startswith("|") and len(caption) < 6:
            if lines[cursor]:
                caption.append(lines[cursor])
            cursor += 1
        table = []
        while cursor < len(lines) and lines[cursor].startswith("|"):
            table.append(lines[cursor])
            cursor += 1
        around = " ".join([title, *caption, *(ln for ln in lines[max(0, index - 3) : index])])
        plain = re.sub(r"and\s+other\s+comprehensive\s+(?:income|loss)", "", around, flags=re.I)
        if len(table) >= 4 and not _OTHER_SCOPE_RE.search(plain):
            yield title, " ".join(caption), table, kind
        index = max(cursor, index + 1)


def read_interim_statements(text: str) -> dict[str, Statement]:
    """The first usable statement of each kind; a balance sheet may run over two tables."""
    found: dict[str, Statement] = {}
    for title, caption, table, kind in _tables(text):
        statement = _read_table(title, caption, table, kind)
        if statement is None:
            continue
        first = found.get(kind)
        if first is None:
            found[kind] = statement
        elif (
            kind == "bs"
            and (first.currency, first.columns) == (statement.currency, statement.columns)
            and not {k for k, _c in first.values} & {k for k, _c in statement.values}
        ):
            first.values |= statement.values
    if "pnl" in found and not _income_adds_up(found["pnl"]):
        del found["pnl"]
    balance = found.get("bs")
    if balance is not None:
        for column in balance.columns:
            parts = [
                balance.values.get((k, column))
                for k in ("total_assets", "total_liabilities", "stockholders_equity")
            ]
            if any(p is None for p in parts) or not _close(parts[0], parts[1] + parts[2]):  # type: ignore[arg-type,operator]
                del found["bs"]
                break
    return found


def ties_to_tagged_year_end(
    statements: Mapping[str, Statement], tagged: Mapping[tuple[str, str, str], Sequence[float]]
) -> bool:
    """The balance sheet repeats the last year end; `tagged` has it by metric, date, currency."""
    balance = statements.get("bs")
    if balance is None:
        return False
    checks = [
        any(abs(value - known) <= 0.005 * abs(known) for known in values)
        for (key, column), value in balance.values.items()
        if key != "cash" and (values := tagged.get((key, column.end, balance.currency)))
    ]
    return len(checks) >= 2 and all(checks)


def interim_observations(
    statements: Mapping[str, Statement],
    *,
    source_key: str,
    document_id: str,
    filed_date: str,
    fy_end_month: int,
    period_scheme: str,
) -> list[dict[str, Any]]:
    """Interim values only: full years and year ends come from the tagged annual report."""
    balance = statements["bs"]
    out: list[dict[str, Any]] = []
    for kind, statement in statements.items():
        if statement.currency != balance.currency:
            continue
        for (key, column), value in statement.values.items():
            family = "interim_report" if period_scheme == "half-year" else "quarterly_report"
            canonical = iso_date_to_fiscal_period(
                column.end,
                form_family=family,
                fy_end_month=fy_end_month,
                period_scheme=period_scheme,
            )
            match = re.fullmatch(r"(\d{4})(Q[1-4]|H1)", canonical or "")
            if match is None or key.startswith("_") or column.duration == "12M":
                continue
            quarter = match.group(2)
            if kind == "bs" and quarter == "Q4":
                continue
            # The date must be the closing date of that quarter, not just fall into it.
            months = 6 if quarter == "H1" else 3 * int(quarter[1])
            if int(column.end[5:7]) != (fy_end_month + months - 1) % 12 + 1:
                continue
            covered = {
                "Q1": ("3M",),
                "Q2": ("3M", "6M"),
                "Q3": ("3M", "9M"),
                "Q4": ("3M",),
                "H1": ("6M",),
            }
            if kind != "bs" and column.duration not in covered[quarter]:
                continue
            per_share = key.startswith("eps_")
            out.append(
                {
                    "source_key": source_key,
                    "statement": kind,
                    "metric_key": key,
                    "label": key.replace("_", " ").capitalize(),
                    "fiscal_year": int(match.group(1)),
                    "fiscal_period": quarter,
                    "period_end": column.end,
                    "duration": column.duration,
                    "basis": "reported",
                    "value": value,
                    "currency": f"{statement.currency}/shares" if per_share else statement.currency,
                    "scale": 1,
                    "decimals": 0,
                    "document_id": document_id,
                    "locator": "section:document",
                    "tier": 2,
                    "source_method": SOURCE_METHOD,
                    "concept": f"html:{kind}:{key}",
                    "verification_status": "verified",
                    "filed_date": filed_date,
                }
            )
    return out


@dataclass
class _EquityTable:
    currency: str
    scale: float
    columns: tuple[Column, ...]
    values: dict[tuple[str, Column], float] = field(default_factory=dict)
    decimals: dict[Column, int] = field(default_factory=dict)
    conflict: bool = False


def _equity_reconciles(a: float, b: float, scale: float, decimals: int) -> bool:
    ulp = float(scale) * (10.0 ** (-max(0, decimals)))
    diff = abs(a - b)
    return diff <= 2.0 * ulp + 1e-6 and diff < 0.05 * max(abs(a), abs(b), 1.0)


def _equity_row_values(
    cells: Sequence[str], columns: Sequence[Column], taken: set[int]
) -> dict[Column, str] | None:
    """Map every printed number or nil dash on a balance-sheet row to its column."""
    printed: dict[int, str] = {}
    for index, cell in enumerate(cells):
        if index == 0 or index in taken:
            continue
        stripped = cell.strip()
        if not stripped:
            continue
        cleaned = re.sub(r"(?:US)?\$|£|€", "", stripped).strip()
        if parse_printed_number(cleaned) is not None:
            printed[index] = stripped
    exact = {c.index: c for c in columns}
    if printed.keys() == exact.keys():
        return {exact[i]: text for i, text in printed.items()}
    signed = bool(printed) and all(re.match(r"\(?(?:US)?[$£€]", text) for text in printed.values())
    if signed and {i - 1 for i in printed} == exact.keys():
        return {exact[i - 1]: text for i, text in printed.items()}
    return None


def _read_equity_bs_table(title: str, caption: str, lines: Sequence[str]) -> _EquityTable | None:
    rows = [_cells(line) for line in lines]
    rows = [r for r in rows if not all(re.fullmatch(r":?-*:?", c) for c in r)]
    header: list[list[str]] = []
    for row in rows[:6]:
        label = row[0].strip()
        if label and not label.startswith("(") and any(re.search(r"\d", c) for c in row[1:]):
            if not any(
                _YEAR_RE.fullmatch(c.strip())
                or _NUMERIC_DATE_RE.search(c)
                or _ISO_DATE_RE.search(c)
                for c in row[1:]
            ):
                break
        if label and not any(c.strip() for c in row[1:]) and header:
            break
        header.append(row)
    if not header:
        return None
    if not _CONSOLIDATED_SCOPE_RE.search(f"{title} {caption}"):
        return None
    stated = " ".join([title, caption, *(" ".join(r) for r in header)])
    scope = re.sub(r"and\s+other\s+comprehensive\s+(?:income|loss)", "", stated, flags=re.I)
    if (
        _OTHER_SCOPE_RE.search(scope)
        or _ENTITY_SCOPE_RE.search(scope)
        or _NOT_REPORTED_RE.search(stated)
    ):
        return None
    if re.search(r"\b(?:billions?|cents?|pence)\b", stated, re.I):
        return None
    currency, unit = _one_currency(stated), _one_unit(stated)
    columns = _columns(f"{title} {caption}", header, "bs")
    if currency is None or unit is None or columns is None:
        return None
    body = rows[len(header) :]
    signs = set(_FOREIGN_SIGN_RE.findall(" ".join(" ".join(r[1:]) for r in body)))
    if any(_one_currency(sign) != currency for sign in signs):
        return None
    dated = {c.index for c in columns}
    taken = {
        index
        for row in header
        for index, cell in enumerate(row)
        if cell.strip() and index not in dated
    }
    table = _EquityTable(currency=currency, scale=unit, columns=columns)
    seen_keys: set[str] = set()
    for row in body:
        label = re.sub(r"\s+", " ", row[0]).strip()
        key = next((k for k, pattern in _EQUITY_BS_MATCHERS if pattern.fullmatch(label)), None)
        if key is None:
            continue
        if key == "_combined_intangibles":
            table.conflict = True
            continue
        printed = _equity_row_values(row, columns, taken)
        if printed is None:
            table.conflict = True
            continue
        parsed_row: dict[Column, tuple[float, int]] = {}
        for column, text in printed.items():
            number = parse_printed_number(re.sub(r"(?:US)?\$|£|€", "", text).strip())
            if number is None or number.percent:
                table.conflict = True
                parsed_row.clear()
                break
            parsed_row[column] = (round(number.preferred_reading * unit, 6), number.decimals)
        if not parsed_row:
            continue
        if key in seen_keys:
            if any(table.values.get((key, col)) != val for col, (val, _d) in parsed_row.items()):
                table.conflict = True
            continue
        seen_keys.add(key)
        for col, (val, dec) in parsed_row.items():
            table.values[(key, col)] = val
            prev_dec = table.decimals.get(col)
            table.decimals[col] = dec if prev_dec is None else min(prev_dec, dec)
    return table if (table.values or table.conflict) else None


def _build_equity_records(candidate: _EquityTable) -> list[dict[str, Any]] | None:
    if candidate.conflict or len(candidate.columns) < 2:
        return None
    records: list[dict[str, Any]] = []
    for column in candidate.columns:
        get = {k: v for (k, c), v in candidate.values.items() if c == column}
        dec = candidate.decimals.get(column, 0)
        scale = candidate.scale

        ta = get.get("total_assets")
        tl = get.get("total_liabilities")
        gw = get.get("goodwill")
        oi = get.get("other_intangibles")
        te = get.get("total_equity")
        tse = get.get("total_shareholders_equity")
        pe = get.get("parent_equity")
        nci = get.get("nci")
        at1 = get.get("at1_equity")

        if te is None and tse is not None:
            te = tse
        elif te is not None and tse is not None:
            if pe is None:
                pe = tse
            elif not (
                _equity_reconciles(tse, pe, scale, dec) or _equity_reconciles(tse, te, scale, dec)
            ):
                return None

        if ta is None or tl is None or te is None or gw is None or oi is None:
            return None
        if pe is None and nci is None:
            return None
        if ta <= 0 or tl < 0 or te <= 0 or gw < 0 or oi < 0:
            return None
        if at1 is not None and (at1 < 0 or at1 >= te):
            return None

        if not _equity_reconciles(ta, tl + te, scale, dec):
            return None
        tle = get.get("total_liabilities_and_equity")
        if tle is not None and not _equity_reconciles(ta, tle, scale, dec):
            return None

        nci_val = 0.0 if nci is None else nci
        if pe is not None:
            if at1 is None:
                if not _equity_reconciles(pe + nci_val, te, scale, dec):
                    return None
                book_value = pe
            else:
                inside = _equity_reconciles(pe + nci_val, te, scale, dec) and pe >= at1
                outside = _equity_reconciles(pe + at1 + nci_val, te, scale, dec)
                if inside and not outside:
                    book_value = round(pe - at1, 6)
                elif outside:
                    book_value = pe
                else:
                    return None
        else:
            book_value = round(te - nci_val - (at1 or 0.0), 6)

        if book_value <= 0:
            return None
        if not _equity_reconciles(book_value + nci_val + (at1 or 0.0), te, scale, dec):
            return None

        intangibles = round(gw + oi, 6)
        if intangibles >= ta:
            return None
        tangible_book_value = round(book_value - intangibles, 6)

        records.append(
            {
                "kind": "interim",
                "period_end": column.end,
                "currency": candidate.currency,
                "scale": scale,
                "total_equity": te,
                "nci": nci_val,
                "at1_equity": at1,
                "book_value": book_value,
                "goodwill": gw,
                "intangibles": intangibles,
                "tangible_book_value": tangible_book_value,
                "locator": "section:document",
            }
        )
    records.sort(key=lambda r: str(r["period_end"]), reverse=True)
    return records


def interim_equity_evidence(text: str) -> list[dict[str, Any]]:
    """Extract self-contained consolidated balance-sheet equity bridges from interim markdown.

    Returns current and comparative records in base units only when the document contains a
    single unambiguous, internally reconciled consolidated balance sheet with distinct goodwill
    and other intangible assets; returns ``[]`` on any missing field, scope mismatch, or conflict.
    """
    candidates: list[_EquityTable] = []
    for title, caption, table_lines, kind in _tables(text):
        if kind != "bs":
            continue
        parsed = _read_equity_bs_table(title, caption, table_lines)
        if parsed is None:
            continue
        if candidates:
            prev = candidates[-1]
            prev_keys = {k for k, _c in prev.values}
            curr_keys = {k for k, _c in parsed.values}
            if (prev.currency, prev.scale, prev.columns) == (
                parsed.currency,
                parsed.scale,
                parsed.columns,
            ) and not (prev_keys & curr_keys):
                prev.values |= parsed.values
                prev.conflict = prev.conflict or parsed.conflict
                for col, dec in parsed.decimals.items():
                    prev_dec = prev.decimals.get(col)
                    prev.decimals[col] = dec if prev_dec is None else min(prev_dec, dec)
                continue
        candidates.append(parsed)

    valid: list[tuple[_EquityTable, list[dict[str, Any]]]] = []
    for candidate in candidates:
        built = _build_equity_records(candidate)
        if built is not None:
            valid.append((candidate, built))

    if not valid:
        return []
    first_candidate, first = valid[0]
    if any(other != first for _cand, other in valid[1:]):
        return []
    by_period = {str(rec["period_end"]): rec for rec in first}
    for candidate in candidates:
        if candidate is first_candidate:
            continue
        for column in candidate.columns:
            rec = by_period.get(column.end)
            if rec is None:
                continue
            if candidate.currency != rec["currency"]:
                return []
            dec = candidate.decimals.get(column, 0)
            scale = max(candidate.scale, float(rec["scale"]))
            for key, rec_field in (
                ("total_equity", "total_equity"),
                ("nci", "nci"),
                ("goodwill", "goodwill"),
            ):
                other_val = candidate.values.get((key, column))
                if other_val is not None and not _equity_reconciles(
                    other_val, float(rec[rec_field]), scale, dec
                ):
                    return []
    return first


def sync_interim_tables_for_company(company: CompanyTarget, store: FilingsStore) -> int:
    """Read the 6-K reports of an issuer with tagged annual accounts, each once per version."""
    tagged: dict[tuple[str, str, str], list[float]] = {}
    for obs in store.list_financial_observations(company.source_key):
        if obs["source_method"] in ("sec_xbrl", "esef_json") and obs["fiscal_period"] == "FY":
            key = (str(obs["metric_key"]), str(obs["period_end"]), str(obs["currency"]))
            tagged.setdefault(key, []).append(float(obs["value"]))
    if not tagged:
        return 0
    rows = store.conn.execute(
        """
        SELECT document_id, filing_date FROM documents
        WHERE source_key = ? AND adapter = 'sec_edgar' AND form_type LIKE '6-K%'
          AND source_bytes >= 100000 AND filing_date <> 'undated'
        ORDER BY filing_date DESC, document_id LIMIT 60
        """,
        (company.source_key,),
    ).fetchall()
    newest_year_end = max(end for _metric, end, _currency in tagged)
    marker = f"{INTERIM_READER_VERSION}|{newest_year_end}"
    written = 0
    for row in rows:
        document_id = str(row["document_id"])
        # A new annual report can confirm a year end that could not be checked before.
        if store.get_meta(f"interim_tables:{document_id}") == marker:
            continue
        text = "\n".join(s.markdown or "" for s in store.get_sections(document_id))
        statements = read_interim_statements(text)
        observations = []
        if ties_to_tagged_year_end(statements, tagged):
            observations = interim_observations(
                statements,
                source_key=company.source_key,
                document_id=document_id,
                filed_date=str(row["filing_date"])[:10],
                fy_end_month=company.fy_end_month,
                period_scheme=company.period_scheme,
            )
        written += store.replace_financial_observations_for_document(
            document_id, SOURCE_METHOD, observations
        )
        store.set_meta(f"interim_tables:{document_id}", marker)
    return written
