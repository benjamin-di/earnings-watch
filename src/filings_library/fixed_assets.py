"""Recover the intangible part of a combined fixed-asset line from its own filing."""

from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import date
from itertools import groupby

from filings_library.models import ExtractedSection


def _amount(token: str) -> int | None:
    if re.fullmatch(r"\(?[0-9]{1,3}(?: [0-9]{3}){0,3}\)?", token) and (
        token.startswith("(") == token.endswith(")")
    ):
        value = int(token.strip("()").replace(" ", ""))
        return -value if token.startswith("(") else value
    return None


def intangible_component(
    sections: Iterable[ExtractedSection], *, end: str, currency: str, fixed_assets: float
) -> float | None:
    """Match a French movement table to the tagged amount, including its comparative column."""
    if currency != "EUR" or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", end):
        return None
    try:
        target = date.fromisoformat(end).strftime("%d/%m/%Y")
    except ValueError:
        return None
    amounts: set[int] = set()
    for section in sections:
        if section.ocr_used or "incorporelles" not in section.markdown.lower():
            continue
        for table, lines in groupby(
            section.markdown.splitlines(), lambda s: s.strip().startswith("|")
        ):
            if not table:
                continue
            rows = [
                [" ".join(c.lower().split()) for c in line.strip().strip("|").split("|")]
                for line in lines
            ]
            header = rows[0]
            if len(header) < 4 or header[0] != "(en m eur)" or header.count(target) != 1:
                continue
            col = header.index(target)
            if col not in (1, len(header) - 1):
                continue
            labels = (
                "immobilisations incorporelles",
                "dont valeurs brutes",
                "dont amortissements et dépréciations",
            )
            if len(rows) < 6 or [r[0] for r in rows[2:5]] != list(labels) or rows[-1][0] != "total":
                continue
            if any(len(r) != len(header) for r in (*rows[2:5], rows[-1])):
                continue
            net, gross, depreciation, total = (_amount(r[col]) for r in (*rows[2:5], rows[-1]))
            if (
                net is not None
                and gross is not None
                and depreciation is not None
                and total is not None
                and total * 1_000_000 == fixed_assets
                and 0 <= net <= total
                and depreciation <= 0
                and gross + depreciation == net
            ):
                amounts.add(net * 1_000_000)
    return float(amounts.pop()) if len(amounts) == 1 else None
