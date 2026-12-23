"""Comparative statutory bank equity and accrued-AT1 ordinary earnings supplements."""

from __future__ import annotations

import calendar
import re
from collections.abc import Sequence
from datetime import date
from typing import Any

from filings_library.store import FilingsStore

_MONTHS = (
    "",
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)

_UNSIGNED = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
_AMOUNT_RE = re.compile(rf"(?:-|-?{_UNSIGNED}|\({_UNSIGNED}\))")


def _norm(text: str) -> str:
    cleaned = (
        text.replace("\u2019", "'")
        .replace("\u2018", "'")
        .replace("\u2013", "-")
        .replace("\u2014", "-")
    )
    return "\n".join(" ".join(line.split()) for line in cleaned.splitlines() if line.strip())


def _parse_num(token: str) -> float:
    t = token.strip()
    if t == "-":
        return 0.0
    if not _AMOUNT_RE.fullmatch(t):
        raise ValueError(f"Invalid numeric token: {token!r}")
    neg = t.startswith("-") or (t.startswith("(") and t.endswith(")"))
    val = float(t.strip("()-").replace(",", ""))
    return -val if neg else val


def _long_date(iso: str) -> str:
    d = date.fromisoformat(iso)
    return f"{d.day} {_MONTHS[d.month]} {d.year}"


def _dot_date(iso: str) -> str:
    d = date.fromisoformat(iso)
    return f"{d:%d.%m.%Y}"


def _slash_date(iso: str) -> str:
    d = date.fromisoformat(iso)
    return f"{d:%d/%m/%Y}"


def _short_slash_date(iso: str) -> str:
    d = date.fromisoformat(iso)
    return f"{d:%d/%m/%y}"


def _prev_year_iso(iso: str) -> str:
    d = date.fromisoformat(iso)
    if d.month == 2 and d.day == calendar.monthrange(d.year, 2)[1]:
        return date(d.year - 1, 2, calendar.monthrange(d.year - 1, 2)[1]).isoformat()
    return d.replace(year=d.year - 1).isoformat()


def _leading_pair(lines: Sequence[str], prefix: str) -> tuple[float, float] | None:
    matches: list[tuple[float, float]] = []
    for line in lines:
        if line.startswith(prefix + " "):
            rest = line[len(prefix) :].split()
            if len(rest) >= 2:
                try:
                    matches.append((_parse_num(rest[0]), _parse_num(rest[1])))
                except ValueError:
                    continue
    return matches[0] if len(matches) == 1 else None


# ---------------------------------------------------------------------------
# 1. Statutory parent profit + Own Funds accrued AT1 + BS/CET1 opening TBV
# ---------------------------------------------------------------------------


def _extract_statutory_is_parent_profit(
    pages: Sequence[tuple[str, str]],
    *,
    col1: str,
    col2: str,
    currency: str,
) -> tuple[float, float, str, float] | None:
    if currency != "EUR":
        return None
    header = f"{col1} {col2} Changes"
    hits: list[tuple[float, float, str, float]] = []
    for loc, raw in pages:
        text = _norm(raw)
        if (
            "Consolidated financial statements" not in text
            or "Consolidated income statement" not in text
            or "(millions of euro)" not in text
            or header not in text
        ):
            continue
        lines = text.splitlines()
        net = _leading_pair(lines, "330. Net income (loss)")
        nci = _leading_pair(lines, "340. Minority interests")
        parent = _leading_pair(lines, "350. Parent Company's net income (loss)")
        if net is None or nci is None or parent is None:
            continue
        if abs((net[0] + nci[0]) - parent[0]) > 0.5 or abs((net[1] + nci[1]) - parent[1]) > 0.5:
            continue
        hits.append((parent[0], parent[1], loc, 1e6))
    return hits[0] if len(hits) == 1 else None


def _extract_own_funds_accrued_at1(
    pages: Sequence[tuple[str, str]],
    *,
    as_of_iso: str,
    currency: str,
) -> tuple[float, str] | None:
    if currency != "EUR":
        return None
    target_long = _long_date(as_of_iso)
    date_re = re.compile(
        r"own funds\s+as at\s+(\d{1,2}\s+[A-Z][a-z]+\s+\d{4})",
        re.IGNORECASE,
    )
    coupon_re = re.compile(
        r"Coupons accrued on (?:the )?Additional Tier 1 issues\s*\(([\d,]+(?:\.\d+)?)\s+million\s+euro\)",
        re.IGNORECASE,
    )
    hits: list[tuple[float, str]] = []
    for loc, raw in pages:
        text = _norm(raw)
        if "own funds" not in text.lower():
            continue
        found_coupons = coupon_re.findall(text)
        if not found_coupons:
            continue
        found_dates = {m.group(1).lower() for m in date_re.finditer(text)}
        if found_dates != {target_long.lower()}:
            return None
        if any(not re.fullmatch(_UNSIGNED, c) for c in found_coupons):
            return None
        vals = {_parse_num(c) for c in found_coupons}
        if len(vals) != 1:
            return None
        val = vals.pop()
        if val < 0:
            return None
        hits.append((val, loc))
    if len(hits) != 1:
        return None
    return hits[0]


def _extract_statutory_bs_and_cet1_equity(
    pages: Sequence[tuple[str, str]],
    *,
    as_of_iso: str,
    currency: str,
) -> dict[str, Any] | None:
    if currency != "EUR":
        return None
    year = int(as_of_iso[:4])
    cur_col = _dot_date(as_of_iso)
    fy_col = f"31.12.{year - 1}"
    assets_hits: list[tuple[str, tuple[float, float], tuple[float, float]]] = []
    liab_hits: list[tuple[str, dict[str, tuple[float, float]], tuple[float, float]]] = []
    cet1_hits: list[tuple[str, tuple[float, float], tuple[float, float], tuple[float, float]]] = []

    equity_lines = (
        ("120", "120. Valuation reserves"),
        ("130", "130. Redeemable shares"),
        ("140", "140. Equity instruments"),
        ("150", "150. Reserves"),
        ("155", "155. Interim dividend (-)"),
        ("160", "160. Share premium reserve"),
        ("170", "170. Share capital"),
        ("180", "180. Treasury shares (-)"),
        ("190", "190. Minority interests (+/-)"),
        ("200", "200. Net income (loss) (+/-)"),
    )

    for loc, raw in pages:
        text = _norm(raw)
        if "(millions of euro)" not in text:
            continue
        lines = text.splitlines()
        is_primary_bs = (
            "Consolidated financial statements" in text
            and "Consolidated balance sheet" in text
            and f"{cur_col} {fy_col} Changes" in text
        )
        if (
            is_primary_bs
            and "Liabilities and Shareholders' Equity" not in text
            and ("Assets" in lines[:8] or f"Assets {cur_col} {fy_col} Changes" in text)
        ):
            intang = _leading_pair(lines, "100. Intangible assets")
            tot_assets = _leading_pair(lines, "Total assets")
            if intang is not None and tot_assets is not None:
                assets_hits.append((loc, intang, tot_assets))
        elif (
            is_primary_bs
            and f"Liabilities and Shareholders' Equity {cur_col} {fy_col} Changes" in text
        ):
            parsed: dict[str, tuple[float, float]] = {}
            ok = True
            for code, prefix in equity_lines:
                pair = _leading_pair(lines, prefix)
                if pair is None:
                    ok = False
                    break
                parsed[code] = pair
            tot_liab_eq = _leading_pair(lines, "Total liabilities and shareholders' equity")
            if ok and tot_liab_eq is not None:
                liab_hits.append((loc, parsed, tot_liab_eq))
        elif (
            "Reconciliation of Shareholders' equity and Common Equity Tier 1 capital" in text
            and f"{cur_col} {fy_col}" in text
        ):
            grp = _leading_pair(lines, "Group Shareholders' equity")
            nci = _leading_pair(lines, "Minority interests")
            tot = _leading_pair(lines, "Shareholders' equity as per the Balance Sheet")
            if grp is not None and nci is not None and tot is not None:
                cet1_hits.append((loc, grp, nci, tot))

    if not (len(assets_hits) == len(liab_hits) == len(cet1_hits) == 1):
        return None

    assets_loc, intang, tot_assets = assets_hits[0]
    liab_loc, eq_map, tot_liab_eq = liab_hits[0]
    cet1_loc, cet1_grp, cet1_nci, cet1_tot = cet1_hits[0]

    # Balance sheet total assets must tie to total liabilities and equity on both columns
    if abs(tot_assets[0] - tot_liab_eq[0]) > 0.5 or abs(tot_assets[1] - tot_liab_eq[1]) > 0.5:
        return None

    # Sum of BS equity lines (excl. 190 Minority interests) must tie to CET1 Group Shareholders' equity
    for col in (0, 1):
        grp_sum = sum(
            eq_map[k][col] for k in ("120", "130", "140", "150", "155", "160", "170", "180", "200")
        )
        nci_val = eq_map["190"][col]
        if (
            abs(grp_sum - cet1_grp[col]) > 0.5
            or abs(nci_val - cet1_nci[col]) > 0.5
            or abs((grp_sum + nci_val) - cet1_tot[col]) > 0.5
        ):
            return None

    at1_cur = eq_map["140"][0]
    if at1_cur < 0 or intang[0] < 0:
        return None
    book_cur = cet1_grp[0] - at1_cur
    tbv_cur = book_cur - intang[0]
    if book_cur <= 0 or tbv_cur <= 0:
        return None

    scale = 1e6
    return {
        "book_value": round(book_cur * scale, 2),
        "intangibles": round(intang[0] * scale, 2),
        "tangible_book_value": round(tbv_cur * scale, 2),
        "ni_cur": eq_map["200"][0],
        "ni_fy": eq_map["200"][1],
        "period_end": as_of_iso,
        "currency": currency,
        "locator": f"{cet1_loc}, {liab_loc}, {assets_loc}",
    }


def _query_pdf_docs(
    store: FilingsStore,
    key: str,
    *,
    form_families: Sequence[str],
    fiscal_period: str,
    period_end: str,
    allow_null_period: bool = False,
) -> list[tuple[str, str | None]]:
    today = date.today().isoformat()
    fam_placeholders = ",".join("?" for _ in form_families)
    period_clause = (
        "(fiscal_period = ? OR fiscal_period IS NULL OR fiscal_period = '')"
        if allow_null_period
        else "fiscal_period = ?"
    )
    sql = f"""
        SELECT document_id, fiscal_period FROM documents
        WHERE source_key = ?
          AND form_family IN ({fam_placeholders})
          AND {period_clause}
          AND source_mime = 'application/pdf'
          AND (filing_date = 'undated' OR filing_date BETWEEN ? AND ?)
    """
    params: list[Any] = [key, *form_families, fiscal_period, period_end, today]
    return [(str(r[0]), r[1]) for r in store.conn.execute(sql, params).fetchall()]


def accrued_at1_ordinary_income(
    store: FilingsStore,
    key: str,
    end: str,
    currency: str,
    bridges: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    """Recover LTM ordinary income after accrued AT1 coupons and dated opening TBV."""
    if currency != "EUR":
        return None
    year, quarter = int(end[:4]), int(end[5:7]) // 3
    if quarter not in (1, 2, 3):
        return None
    fp = f"{year}Q{quarter}"
    prior_fp = f"{year - 1}Q{quarter}"
    fy = f"{year - 1}FY"
    prior_end = _prev_year_iso(end)
    fy_end = f"{year - 1}-12-31"

    ar_docs = _query_pdf_docs(
        store, key, form_families=("annual_report",), fiscal_period=fy, period_end=fy_end
    )
    cur_docs = _query_pdf_docs(
        store, key, form_families=("interim_report",), fiscal_period=fp, period_end=end
    )
    prior_docs = _query_pdf_docs(
        store, key, form_families=("interim_report",), fiscal_period=prior_fp, period_end=prior_end
    )

    ar_candidates: list[tuple[str, float, float, str, str]] = []
    for doc_id, _ in ar_docs:
        pages = [(s.locator, s.markdown) for s in store.get_sections(doc_id) if not s.ocr_used]
        inc = _extract_statutory_is_parent_profit(
            pages, col1=str(year - 1), col2=str(year - 2), currency=currency
        )
        at1 = _extract_own_funds_accrued_at1(pages, as_of_iso=fy_end, currency=currency)
        if inc and at1:
            ar_candidates.append((doc_id, inc[0], at1[0], inc[2], at1[1]))

    cur_candidates: list[tuple[str, float, float, float, str, str, dict[str, Any] | None]] = []
    for doc_id, _ in cur_docs:
        pages = [(s.locator, s.markdown) for s in store.get_sections(doc_id) if not s.ocr_used]
        inc = _extract_statutory_is_parent_profit(
            pages, col1=_dot_date(end), col2=_dot_date(prior_end), currency=currency
        )
        at1 = _extract_own_funds_accrued_at1(pages, as_of_iso=end, currency=currency)
        eq = _extract_statutory_bs_and_cet1_equity(pages, as_of_iso=end, currency=currency)
        if inc and at1:
            cur_candidates.append((doc_id, inc[0], inc[1], at1[0], inc[2], at1[1], eq))

    prior_candidates: list[tuple[str, float, float, str, str, dict[str, Any] | None]] = []
    for doc_id, _ in prior_docs:
        pages = [(s.locator, s.markdown) for s in store.get_sections(doc_id) if not s.ocr_used]
        inc = _extract_statutory_is_parent_profit(
            pages,
            col1=_dot_date(prior_end),
            col2=_dot_date(_prev_year_iso(prior_end)),
            currency=currency,
        )
        at1 = _extract_own_funds_accrued_at1(pages, as_of_iso=prior_end, currency=currency)
        eq = _extract_statutory_bs_and_cet1_equity(pages, as_of_iso=prior_end, currency=currency)
        if inc and at1:
            prior_candidates.append((doc_id, inc[0], at1[0], inc[2], at1[1], eq))

    if not (len(ar_candidates) == len(cur_candidates) == len(prior_candidates) == 1):
        return None

    ar_doc, fy_parent, fy_at1, ar_is_loc, ar_at1_loc = ar_candidates[0]
    cur_doc, ytd_parent, prior_ytd_comp, ytd_at1, cur_is_loc, cur_at1_loc, cur_eq = cur_candidates[
        0
    ]
    prior_doc, prior_ytd, prior_at1, prior_is_loc, prior_at1_loc, prior_eq = prior_candidates[0]

    # Acquisition / restatement protection:
    # 1) Comparative prior YTD in current interim IS must equal prior interim's reported YTD
    if abs(prior_ytd_comp - prior_ytd) > 0.5:
        return None
    # 2) Current interim BS comparative FY net income must equal annual report parent profit
    if cur_eq is None:
        return None
    if abs(cur_eq["ni_cur"] - ytd_parent) > 0.5 or abs(cur_eq["ni_fy"] - fy_parent) > 0.5:
        return None

    net_at1 = fy_at1 + ytd_at1 - prior_at1
    if prior_at1 > fy_at1 or net_at1 < 0:
        return None

    ltm_ordinary_m = (fy_parent + ytd_parent - prior_ytd) - net_at1
    result: dict[str, Any] = {
        "value": round(ltm_ordinary_m * 1e6, 2),
        "period_end": end,
        "currency": currency,
        "document_id": cur_doc,
        "locator": f"{cur_is_loc}, {cur_at1_loc}",
        "annual_document_id": ar_doc,
        "annual_locator": f"{ar_is_loc}, {ar_at1_loc}",
        "prior_document_id": prior_doc,
        "prior_locator": f"{prior_is_loc}, {prior_at1_loc}",
        "at1_basis": "accrued_own_funds",
        "detail": (
            "Adjusted ordinary profit: consolidated parent profit less accrued AT1 coupons from "
            f"Own Funds disclosures (FY + YTD - prior YTD, EUR millions; distinct from statutory "
            f"IAS 33 EPS which does not deduct AT1 coupons; {cur_is_loc}, {cur_at1_loc})."
        ),
    }

    # Verify closing bridge agreement if closing TBV is present, then attach dated opening TBV
    cur_period = f"{year}-Q{quarter}"
    cur_bridge = bridges.get(cur_period)
    closing_ok = bool(
        cur_bridge
        and cur_bridge.get("period_end") == end
        and cur_bridge.get("currency") == currency
        and isinstance(cur_bridge.get("tangible_book_value"), (float, int))
        and abs(cur_bridge["tangible_book_value"] - cur_eq["tangible_book_value"]) <= 1.5e6
    )

    if closing_ok and prior_eq is not None and abs(prior_eq["ni_cur"] - prior_ytd) <= 0.5:
        result["opening"] = {
            "book_value": prior_eq["book_value"],
            "tangible_book_value": prior_eq["tangible_book_value"],
            "period_end": prior_end,
            "currency": currency,
            "document_id": prior_doc,
            "locator": prior_eq["locator"],
        }
    return result


# ---------------------------------------------------------------------------
# 2. Null-period consolidated interim report + reclassified BS reconciliation
# ---------------------------------------------------------------------------


def _validate_consolidated_interim_cover(
    pages: Sequence[tuple[str, str]],
    *,
    as_of_iso: str,
) -> bool:
    cover_pages = [text for loc, text in pages[:2] if loc in ("page:1", "page:2")]
    if not cover_pages:
        return False
    cover = _norm("\n".join(cover_pages))
    low = cover.lower()
    if "consolidated" not in low or (
        "interim report" not in low and "interim statement" not in low
    ):
        return False
    target_long = _long_date(as_of_iso).lower()
    if target_long not in low:
        return False
    other_dates = {
        m.group(1).lower() for m in re.finditer(r"as at\s+(\d{1,2}\s+[a-z]+\s+\d{4})", low)
    }
    if other_dates and other_dates != {target_long}:
        return False
    return True


def _extract_reclassified_bs_reconciliation(
    pages: Sequence[tuple[str, str]],
    *,
    as_of_iso: str,
) -> dict[str, Any] | None:
    target_long = _long_date(as_of_iso)
    col_short = _short_slash_date(as_of_iso)
    hits: list[dict[str, Any]] = []

    for (assets_loc, raw_a), (liab_loc, raw_l) in zip(pages, pages[1:], strict=False):
        ta = _norm(raw_a)
        tl = _norm(raw_l)
        if (
            f"Reconciliation of the reclassified balance sheet and related accounting schedule as at {target_long}"
            not in ta
            or f"Balance-sheet Items - Assets {col_short}" not in ta
            or f"Balance-sheet Items - Liabilities {col_short}" not in tl
        ):
            continue

        a_lines = ta.splitlines()
        l_lines = tl.splitlines()

        # Assets: 100 Intangible assets, optional - of which goodwill, Total Assets
        intang_val: float | None = None
        goodwill_val: float | None = None
        tot_assets: float | None = None
        for line in a_lines:
            if line.startswith("100 Intangible assets "):
                rest = line[len("100 Intangible assets ") :].strip()
                if rest.endswith("Intangible assets"):
                    tokens = rest[: -len("Intangible assets")].split()
                    if len(tokens) >= 2:
                        try:
                            left_v = _parse_num(tokens[0])
                            right_v = _parse_num(tokens[-1])
                            if abs(left_v - right_v) <= 0.1:
                                intang_val = left_v
                        except ValueError:
                            pass
            elif line.startswith("- of which goodwill "):
                tokens = line[len("- of which goodwill ") :].split()
                if tokens:
                    try:
                        goodwill_val = _parse_num(tokens[0])
                    except ValueError:
                        pass
            elif line.startswith("Total Assets "):
                tokens = line[len("Total Assets ") :].split()
                if tokens:
                    try:
                        tot_assets = _parse_num(tokens[0])
                    except ValueError:
                        pass

        if intang_val is None or tot_assets is None or intang_val < 0:
            continue
        if goodwill_val is not None and (goodwill_val < 0 or goodwill_val > intang_val + 0.1):
            continue

        # Liabilities & Equity: Group net equity + components a)..h) + NCI + Total
        group_eq: float | None = None
        nci_val: float | None = None
        tot_liab_eq: float | None = None
        comp_labels = (
            ("a", "a) Valuation reserves"),
            ("b", "b) Redeemable shares"),
            ("c", "c) Equity Instruments"),
            ("d", "d) Reserves"),
            ("e", "e) Share premium"),
            ("f", "f) Share capital"),
            ("g", "g) Treasury shares (-)"),
            ("h", "h) Net profit (loss) for the period"),
        )
        comps: dict[str, float] = {}

        for line in l_lines:
            if line.endswith(" Group net equity"):
                tokens = line[: -len(" Group net equity")].split()
                if tokens:
                    try:
                        group_eq = _parse_num(tokens[-1])
                    except ValueError:
                        pass
            elif line.startswith("190 Non-controlling interests (+/-) "):
                tokens = line[len("190 Non-controlling interests (+/-) ") :].split()
                if tokens:
                    try:
                        nci_val = _parse_num(tokens[0])
                    except ValueError:
                        pass
            elif line.startswith("Total Liabilities and Shareholders' Equity "):
                tokens = line[len("Total Liabilities and Shareholders' Equity ") :].split()
                if tokens:
                    try:
                        tot_liab_eq = _parse_num(tokens[0])
                    except ValueError:
                        pass
            for key_c, suffix in comp_labels:
                if line.endswith(suffix):
                    prefix_part = line[: -len(suffix)].strip()
                    tokens = prefix_part.split()
                    if tokens:
                        try:
                            comps[key_c] = _parse_num(tokens[-1])
                        except ValueError:
                            pass

        if (
            group_eq is None
            or tot_liab_eq is None
            or len(comps) != len(comp_labels)
            or abs(tot_assets - tot_liab_eq) > 0.2
        ):
            continue
        if abs(sum(comps.values()) - group_eq) > 0.2:
            continue
        eq_instr = comps["c"]
        if eq_instr < 0:
            continue
        ordinary_book = group_eq - eq_instr
        if ordinary_book <= 0 or intang_val >= ordinary_book:
            continue

        hits.append(
            {
                "ordinary_book": ordinary_book,
                "equity_instruments": eq_instr,
                "intangibles": intang_val,
                "nci": nci_val,
                "locator": f"{assets_loc}, {liab_loc}",
            }
        )

    return hits[0] if len(hits) == 1 else None


def reconcile_reclassified_bs_equity(
    store: FilingsStore,
    key: str,
    end: str,
    currency: str,
    bridges: dict[str, dict[str, Any]],
) -> None:
    """Replace stale/carried intangibles on closing bridge using consolidated reconciliation."""
    year, quarter = int(end[:4]), int(end[5:7]) // 3
    if quarter not in (1, 2, 3):
        return
    period = f"{year}-Q{quarter}"
    cur_bridge = bridges.get(period)
    if (
        not cur_bridge
        or cur_bridge.get("period_end") != end
        or cur_bridge.get("currency") != currency
    ):
        return
    # Only intervene when closing bridge has stale/carried/missing intangibles
    needs_fix = bool(
        cur_bridge.get("intangibles_carried_forward")
        or cur_bridge.get("intangibles_carried_from")
        or cur_bridge.get("tangible_book_value") is None
        or cur_bridge.get("intangibles") is None
    )
    if not needs_fix:
        return
    bridge_bv = cur_bridge.get("book_value")
    if not isinstance(bridge_bv, (int, float)) or bridge_bv <= 0:
        return

    fp = f"{year}Q{quarter}"
    docs = _query_pdf_docs(
        store,
        key,
        form_families=("interim_report",),
        fiscal_period=fp,
        period_end=end,
        allow_null_period=True,
    )
    matches: list[tuple[str, dict[str, Any], float]] = []
    for doc_id, _ in docs:
        pages = [(s.locator, s.markdown) for s in store.get_sections(doc_id) if not s.ocr_used]
        if not _validate_consolidated_interim_cover(pages, as_of_iso=end):
            continue
        rec = _extract_reclassified_bs_reconciliation(pages, as_of_iso=end)
        if not rec:
            continue
        # Confirm exact scale (1e6 or 1e3) by tying ordinary book to existing closing bridge
        matched_scale: float | None = None
        for scale in (1e6, 1e3):
            if abs(rec["ordinary_book"] * scale - float(bridge_bv)) <= max(
                scale * 0.5, float(bridge_bv) * 1e-4
            ):
                matched_scale = scale
                break
        if matched_scale is None:
            continue
        if (
            rec["nci"] is not None
            and isinstance(cur_bridge.get("nci"), (int, float))
            and abs(rec["nci"] * matched_scale - float(cur_bridge["nci"])) > matched_scale
        ):
            continue
        matches.append((doc_id, rec, matched_scale))

    if len(matches) != 1:
        return

    doc_id, rec, scale = matches[0]
    intang = round(rec["intangibles"] * scale, 2)
    tbv = round(float(bridge_bv) - intang, 2)
    if tbv <= 0:
        return

    cur_bridge["intangibles"] = intang
    cur_bridge["tangible_book_value"] = tbv
    if cur_bridge.get("at1_equity") is None:
        cur_bridge["at1_equity"] = round(rec["equity_instruments"] * scale, 2)
    for stale_key in (
        "intangibles_carried_forward",
        "intangibles_carried_from",
        "unresolved_fixed_assets",
        "missing_deductions",
    ):
        cur_bridge.pop(stale_key, None)
    cur_bridge["equity_evidence"] = {
        "document_id": doc_id,
        "locator": rec["locator"],
        "kind": "reclassified_bs_reconciliation",
        "scope": "group",
        "scale": scale,
        "currency": currency,
        "period_end": end,
    }


# ---------------------------------------------------------------------------
# 3. Statutory ordinary book opening when fixed assets group intangibles
# ---------------------------------------------------------------------------


def _extract_grouped_fixed_assets_ordinary_book(
    pages: Sequence[tuple[str, str]],
    *,
    as_of_iso: str,
    currency: str,
) -> dict[str, Any] | None:
    if currency != "EUR":
        return None
    year = int(as_of_iso[:4])
    header = f"In EUR m {_slash_date(as_of_iso)} 31/12/{year - 1}"
    hits: list[dict[str, Any]] = []
    for loc, raw in pages:
        text = _norm(raw)
        if (
            "CONSOLIDATED BALANCE SHEET" not in text
            or text.count(header) != 2
            or "Tangible and intangible fixed assets " not in text
        ):
            continue
        parts = text.split(header)
        a_lines = parts[1].splitlines()
        l_lines = parts[2].splitlines()

        tot_assets = _leading_pair(a_lines, "Total")
        tot_liab = _leading_pair(l_lines, "Total liabilities")
        issued = _leading_pair(l_lines, "Issued common stocks and capital reserves")
        at1 = _leading_pair(l_lines, "Other equity instruments")
        retained = _leading_pair(l_lines, "Retained earnings")
        net_inc = _leading_pair(l_lines, "Net income")
        sub_total = _leading_pair(l_lines, "Sub-total")
        oci = _leading_pair(l_lines, "Unrealised or deferred capital gains and losses")
        group_share = _leading_pair(l_lines, "Sub-total equity, Group share")
        nci = _leading_pair(l_lines, "Non-controlling interests")
        tot_eq = _leading_pair(l_lines, "Total equity")
        tot_liab_eq = _leading_pair(l_lines, "Total")

        fields = (
            tot_assets,
            tot_liab,
            issued,
            at1,
            retained,
            net_inc,
            sub_total,
            oci,
            group_share,
            nci,
            tot_eq,
            tot_liab_eq,
        )
        if any(f is None for f in fields):
            continue
        assert (
            tot_assets
            and tot_liab
            and issued
            and at1
            and retained
            and net_inc
            and sub_total
            and oci
            and group_share
            and nci
            and tot_eq
            and tot_liab_eq
        )

        valid = True
        for col in (0, 1):
            if (
                abs((issued[col] + at1[col] + retained[col] + net_inc[col]) - sub_total[col]) > 1.0
                or abs((sub_total[col] + oci[col]) - group_share[col]) > 1.0
                or abs((group_share[col] + nci[col]) - tot_eq[col]) > 1.0
                or abs((tot_liab[col] + tot_eq[col]) - tot_liab_eq[col]) > 1.0
                or abs(tot_assets[col] - tot_liab_eq[col]) > 1.0
            ):
                valid = False
                break
        if not valid or at1[0] < 0:
            continue
        ordinary_cur = group_share[0] - at1[0]
        if ordinary_cur <= 0:
            continue
        hits.append(
            {
                "book_value": round(ordinary_cur * 1e6, 2),
                "annual_comparator": round((group_share[1] - at1[1]) * 1e6, 2),
                "tangible_book_value": None,
                "period_end": as_of_iso,
                "currency": currency,
                "locator": loc,
            }
        )
    return hits[0] if len(hits) == 1 else None


def with_ordinary_balances(
    store: FilingsStore,
    key: str,
    end: str,
    currency: str,
    bridges: dict[str, dict[str, Any]],
    income: dict[str, Any],
) -> dict[str, Any]:
    """Match book-only interim statements without replacing the full annual balance sheet."""
    year, quarter = int(end[:4]), int(end[5:7]) // 3
    if quarter not in (1, 2, 3) or income.get("opening") or income.get("period_end") != end:
        return income

    def read_balance(when: str) -> dict[str, Any] | None:
        docs = _query_pdf_docs(
            store,
            key,
            form_families=("results_release", "interim_report"),
            fiscal_period=f"{when[:4]}Q{quarter}",
            period_end=when,
        )
        hits = []
        for doc_id, _ in docs:
            pages = [(s.locator, s.markdown) for s in store.get_sections(doc_id) if not s.ocr_used]
            found = _extract_grouped_fixed_assets_ordinary_book(
                pages, as_of_iso=when, currency=currency
            )
            if found:
                hits.append(dict(found, document_id=doc_id))
        return hits[0] if len(hits) == 1 else None

    closing = None
    current = bridges.get(f"{year}-Q{quarter}")
    if current is not None:
        if (
            current.get("period_end") != end
            or current.get("currency") != currency
            or current.get("missing_deductions")
            or not isinstance(current.get("book_value"), (float, int))
        ):
            return income
    else:
        annual = bridges.get(f"FY{year - 1}")
        if (
            not annual
            or annual.get("period_end") != f"{year - 1}-12-31"
            or annual.get("currency") != currency
            or annual.get("missing_deductions")
            or not isinstance(annual.get("book_value"), (int, float))
        ):
            return income
        closing = read_balance(end)
        if (
            not closing
            or closing["document_id"] != income.get("document_id")
            or abs(closing["annual_comparator"] - annual["book_value"]) > 1e6
        ):
            return income
    opening = read_balance(_prev_year_iso(end))
    if not opening:
        return income
    if closing is None:
        return dict(income, opening=opening)
    return dict(income, opening=opening, closing=closing)
