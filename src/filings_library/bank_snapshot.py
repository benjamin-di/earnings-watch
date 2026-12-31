"""One stored line per company for the bank comparison, so opening it reads instead of recomputing.

The worker writes the line at the end of each company's pass. It holds the exact inputs the
company's own page would show. A line written by other code, or before the company's figures last
changed, is ignored and computed afresh.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable, Collection
from functools import cache
from pathlib import Path
from typing import Any

from filings_library.cas import ContentAddressedStore
from filings_library.store import FilingsStore

_META = "bank_snapshot:"
_ERROR_META = "bank_snapshot_error:"


@cache
def _code_version() -> str:
    digest = hashlib.sha256()
    for path in sorted(Path(__file__).parent.glob("*.py")):
        digest.update(path.name.encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()[:16]


def _data_version(store: FilingsStore, source_key: str) -> str:
    """A digest of the company's figures and statements, the time of writing having whole seconds."""
    digest = hashlib.sha256()
    for query in (
        "SELECT name, ticker, sec_cik, fy_end_month, period_scheme FROM companies WHERE source_key=?",
        "SELECT cik, facts_sha256 FROM company_facts WHERE source_key=?",
        "SELECT signature, template_kind, updated_at FROM financial_mappings"
        " WHERE source_key=? AND source_kind='databook_xlsx' ORDER BY signature",
        "SELECT value FROM schema_meta WHERE key='release_receipts:' || ?",
        # A workbook, an undated release or a regulatory report can change the numerator
        # or capital basis independently of projected observations and statement trees.
        "SELECT d.document_id, d.form_family, d.form_type, d.fiscal_period, d.filing_date,"
        " d.period_end, d.adapter, d.external_id, d.source_mime, d.source_bytes, d.markdown_sha256, d.title,"
        " (SELECT MAX(s.id) FROM sections s WHERE s.document_id=d.document_id)"
        " FROM documents d WHERE d.source_key=? ORDER BY d.document_id",
        "SELECT id, document_id, source_method, concept, statement, filed_date, metric_key, fiscal_year, fiscal_period, period_end, duration, basis, value, currency, tier,"
        " verification_status, updated_at FROM financial_observations WHERE source_key = ?"
        " ORDER BY id",
        # Replacing a report's sections gives them new IDs even if the XBRL tree is unchanged.
        "SELECT t.document_id, t.tree_sha256, (SELECT MAX(s.id) FROM sections s"
        " WHERE s.document_id = t.document_id AND t.form_type = 'ESEF')"
        " FROM filing_statement_trees t WHERE t.source_key = ? ORDER BY t.document_id",
    ):
        for row in store.conn.execute(query, (source_key,)):
            digest.update(repr(tuple(row)).encode())
    return digest.hexdigest()[:16]


def bank_line(statements: dict[str, Any]) -> dict[str, Any] | None:
    """The comparison inputs of one `statements()` answer; `None` for a company that is no bank."""
    inputs = statements.get("valuation_inputs")
    if statements.get("template") != "bank" or not isinstance(inputs, dict):
        return None
    if inputs.get("template") != "bank":
        return None
    warnings = [
        str(check.get("message") or check.get("check_id") or "")
        for check in statements.get("checks") or []
        if isinstance(check, dict) and check.get("status") == "warn"
    ]
    return {
        "source_key": str(statements.get("source_key") or ""),
        "ticker": str(statements.get("ticker") or ""),
        "name": str(statements.get("name") or ""),
        "inputs": inputs,
        "warnings": warnings,
    }


def write_bank_snapshot(
    store: FilingsStore,
    source_key: str,
    line: dict[str, Any] | None,
    *,
    expected_data_version: str | None = None,
) -> bool:
    with store.transaction():
        current = _data_version(store, source_key)
        if expected_data_version is not None and current != expected_data_version:
            return False
        row = {"code": _code_version(), "data": current, "bank": line}
        store.set_meta(_META + source_key, json.dumps(row))
        store.delete_meta(_ERROR_META + source_key)
        return True


def record_bank_snapshot_failure(
    store: FilingsStore,
    source_key: str,
    error: str,
    *,
    expected_data_version: str | None = None,
) -> bool:
    """Record a snapshot refresh failure for this input version without discarding the last good snapshot."""
    with store.transaction():
        current = _data_version(store, source_key)
        if expected_data_version is not None and current != expected_data_version:
            return False
        row = {"code": _code_version(), "data": current, "error": error}
        store.set_meta(_ERROR_META + source_key, json.dumps(row))
        return True


def refresh_bank_snapshot(store: FilingsStore, cas: ContentAddressedStore, source_key: str) -> bool:
    """Compute and store one bank snapshot unless its inputs changed during computation."""
    from filings_library.service import FilingsService, StaticScopeResolver

    before_version = _data_version(store, source_key)
    service = FilingsService(store, cas, StaticScopeResolver({}))
    try:
        line = service.compute_bank_line_sync(source_key)
    except Exception as exc:
        record_bank_snapshot_failure(
            store, source_key, str(exc), expected_data_version=before_version
        )
        raise
    return write_bank_snapshot(store, source_key, line, expected_data_version=before_version)


def stale_bank_snapshots(store: FilingsStore, source_keys: Collection[str]) -> list[str]:
    """Companies without a line that matches this code and their present figures."""
    return [key for key in source_keys if _read(store, key) is None]


def bank_lines_checked(
    store: FilingsStore,
    source_keys: Collection[str],
    compute: Callable[[str], dict[str, Any] | None],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Return `(lines, incomplete_keys)` without letting one company's failure abort the batch."""
    lines: list[dict[str, Any]] = []
    incomplete: list[str] = []
    for key in sorted(source_keys):
        stored = _read(store, key)
        if stored is not None:
            line = stored["bank"]
        else:
            try:
                line = compute(key)
            except Exception:
                logging.getLogger(__name__).exception("bank comparison unavailable for %s", key)
                incomplete.append(key)
                continue
        if line is not None:
            lines.append(line)
    return lines, incomplete


def bank_lines(
    store: FilingsStore,
    source_keys: Collection[str],
    compute: Callable[[str], dict[str, Any] | None],
) -> list[dict[str, Any]]:
    """The banks among `source_keys`, stored lines first and computed only where there is none."""
    lines: list[dict[str, Any]] = []
    for key in sorted(source_keys):
        stored = _read(store, key)
        line = stored["bank"] if stored is not None else compute(key)
        if line is not None:
            lines.append(line)
    return lines


def _read_refresh_error(
    store: FilingsStore, source_key: str, *, data_version: str
) -> dict[str, Any] | None:
    try:
        row = json.loads(store.get_meta(_ERROR_META + source_key) or "null")
    except ValueError:
        return None
    if not isinstance(row, dict) or row.get("code") != _code_version():
        return None
    return row if row.get("data") == data_version else None


def _read(store: FilingsStore, source_key: str) -> dict[str, Any] | None:
    try:
        row = json.loads(store.get_meta(_META + source_key) or "null")
    except ValueError:
        return None
    if not isinstance(row, dict) or row.get("code") != _code_version() or "bank" not in row:
        return None
    current = _data_version(store, source_key)
    if row.get("data") != current:
        return None
    if _read_refresh_error(store, source_key, data_version=current) is not None:
        return None
    return row
