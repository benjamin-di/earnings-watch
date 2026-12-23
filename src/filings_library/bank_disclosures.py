"""Reconcile supplementary quarterly disclosures against the selected financial statements."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import date
from typing import Any

from filings_library.bank_capital import attach_disclosures
from filings_library.interim_tables import interim_equity_evidence
from filings_library.store import FilingsStore

Row = dict[str, Any]
# Keep snapshot invalidation and the set of eligible source documents in lockstep.
REPORTS = """SELECT d.document_id, d.form_family, d.form_type, d.fiscal_period, d.filing_date,
    (SELECT MAX(s.id) FROM sections s WHERE s.document_id=d.document_id) AS revision
    FROM documents d WHERE d.source_key=? AND d.fiscal_period GLOB '????Q[1234]'
      AND ((d.form_family IN ('results_release','presentation') AND d.source_mime='application/pdf')
        OR (d.adapter='sec_edgar' AND d.form_type='6-K' AND d.source_bytes>=100000))
    ORDER BY d.fiscal_period DESC,d.filing_date DESC,d.document_id LIMIT 24"""


def _close(a: float | None, b: float | None, precision: float) -> bool:
    return a is not None and b is not None and abs(a - b) <= precision


def reconcile_equity(rows: Sequence[Row], annual: Row, current: Row | None) -> Row | None:
    """Rows are from one report, limited to its current column and the previous year-end."""
    # A consolidated balance sheet and the same report's tangible-equity table
    # can both give the full pair. Keep the statutory amounts when they agree.
    if len(rows) == 4 and {r["kind"] for r in rows} == {"statutory", "owners"}:
        pairs = [
            sorted((r for r in rows if r["kind"] == kind), key=lambda r: r["period_end"])
            for kind in ("statutory", "owners")
        ]
        if any(len(pair) != 2 for pair in pairs) or any(
            a[key] != b[key]
            for a, b in zip(*pairs, strict=True)
            for key in (
                "period_end",
                "currency",
                "at1_equity",
                "book_value",
                "intangibles",
                "tangible_book_value",
            )
        ):
            return None
        rows = pairs[0]
    if len(rows) != 2:
        return None
    prior, new = sorted(rows, key=lambda r: r["period_end"])
    kind = new["kind"]
    if (
        prior["kind"] != kind
        or prior["period_end"] != annual["period_end"]
        or prior["currency"] != annual["currency"]
        or new["currency"] != annual["currency"]
        or not annual["currency"]
        or new["period_end"] <= prior["period_end"]
    ):
        return None
    if any(
        r.get(k) is None for r in rows for k in ("book_value", "intangibles", "tangible_book_value")
    ):
        return None
    for row in rows:
        if not _close(row["tangible_book_value"], row["book_value"] - row["intangibles"], 0.01):
            return None
    # Annual book and TBV are independent anchors. The rounded panel sums printed millions.
    tolerance = prior["scale"] if kind == "panel" else 0.01
    if any(
        not _close(prior[k], annual.get(k), tolerance)
        for k in ("book_value", "tangible_book_value")
    ):
        return None
    for key in ("nci", "total_equity", "at1_equity"):
        if kind == "panel" and key != "at1_equity":
            continue
        if (
            prior.get(key) is not None
            and annual.get(key) is not None
            and not _close(prior[key], annual[key], tolerance)
        ):
            return None
    if annual.get("at1_equity") and new.get("at1_equity") is None:
        return None
    if current is not None and (
        current["currency"] != new["currency"] or current["period_end"] != new["period_end"]
    ):
        return None
    if kind == "interim":
        if current is not None or (annual.get("nci") and new.get("nci") is None):
            return None
        return dict(new)
    if current is None or current.get("at1_equity") is not None or new.get("at1_equity") is None:
        return None
    owners = current.get("book_value")
    at1 = new["at1_equity"]
    if owners is None or not _close(owners, new["book_value"] + at1, new["scale"]):
        return None
    if kind == "statutory":
        if not all(
            _close(current.get(k), new.get(k), new["scale"]) for k in ("total_equity", "nci")
        ):
            return None
        return dict(new, at1_in_parent_equity=False)
    if kind not in ("owners", "panel"):
        return None
    if current.get("nci") is None or not _close(
        current.get("total_equity"), owners + current["nci"], new["scale"]
    ):
        return None
    if kind == "owners" and any(
        new.get(k) is not None and not _close(new[k], current[k], new["scale"])
        for k in ("total_equity", "nci")
    ):
        return None
    if not _close(current.get("intangibles"), new["intangibles"], new["scale"]):
        return None
    # Use the precise workbook values. Only the instrument principal is missing.
    book = round(owners - at1, 2)
    tbv = round(book - current["intangibles"], 2)
    if not _close(tbv, new["tangible_book_value"], new["scale"] * 1.5):
        return None
    return dict(
        current, book_value=book, at1_equity=at1, at1_in_parent_equity=True, tangible_book_value=tbv
    )


def supplement_bank_statements(
    store: FilingsStore,
    key: str,
    bridge: dict[str, Row],
    quarter_meta: Mapping[str, Row],
    trees: Sequence[Row],
    observations: list[Row],
) -> None:
    """Only calendar quarters with an explicit reporting period are eligible."""
    from filings_library.pdf_equity import equity_evidence

    candidates: dict[str, list[Row]] = {}
    pages: list[tuple[str, str, str, str]] = []

    def propose(doc: str, period: str, end: str, rows: Sequence[Row]) -> None:
        annual = bridge.get(f"FY{int(end[:4]) - 1}")
        if not annual or not annual["period_end"].endswith("-12-31"):
            return
        pair = [r for r in rows if r["period_end"] in (end, annual["period_end"])]
        result = reconcile_equity(pair, annual, bridge.get(period))
        if not result:
            return
        item = next(
            r for r in pair if r["period_end"] == end and r["kind"] == result.get("kind", r["kind"])
        )
        result["equity_evidence"] = {
            "document_id": doc,
            "locator": item["locator"],
            "kind": item["kind"],
            "scope": "group",
            "scale": item["scale"],
            "currency": item["currency"],
            "period_end": end,
            "comparative": annual["period_end"],
            "statement_document_id": quarter_meta.get(period, {}).get("document_id") or doc,
        }
        candidates.setdefault(period, []).append(result)

    for report in store.conn.execute(REPORTS, (key,)):
        fp = report["fiscal_period"]
        if not re.fullmatch(r"[1-9]\d{3}Q[1-4]", fp):
            continue
        end = fp[:4] + ("-03-31", "-06-30", "-09-30", "-12-31")[int(fp[-1]) - 1]
        filed = report["filing_date"]
        today = date.today().isoformat()
        if (
            not report["revision"]
            or end > today
            or (filed != "undated" and not end <= filed <= today)
        ):
            continue
        doc = report["document_id"]
        period = fp[:4] + "-" + fp[4:]
        if report["form_type"] == "6-K" and (
            report["filing_date"] == "undated" or period in bridge
        ):
            continue
        sections = [(s.locator, s.markdown) for s in store.get_sections(doc) if not s.ocr_used]
        if report["form_type"] == "6-K":
            propose(
                doc,
                period,
                end,
                interim_equity_evidence("\n".join(text for _, text in sections)),
            )
            continue
        pages.extend((doc, loc, text, end) for loc, text in sections if "cet1" in text.lower())
        if (
            report["form_family"] == "results_release"
            and quarter_meta.get(period, {}).get("form_type") == "Databook"
        ):
            propose(doc, period, end, equity_evidence(sections))
    attach_disclosures(observations, pages)
    for tree in trees:
        if tree.get("source_method") != "databook_xlsx" or not tree.get("equity_evidence"):
            continue
        for period, meta in quarter_meta.items():
            if meta.get("document_id") == tree["document_id"] and re.fullmatch(
                r"\d{4}-Q[123]", period
            ):
                propose(tree["document_id"], period, meta["period_end"], tree["equity_evidence"])
    for period, choices in candidates.items():
        if (
            len(
                {
                    tuple(
                        r.get(k)
                        for k in ("total_equity", "nci", "at1_equity", "book_value", "intangibles")
                    )
                    for r in choices
                }
            )
            == 1
        ):
            bridge[period] = choices[0]
