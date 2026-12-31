"""Fail-first regression tests for Track 1 Slice B: bank snapshot integrity & live degraded coverage."""

from __future__ import annotations

import io
import json
import subprocess
from pathlib import Path
from typing import Any

import openpyxl
import pytest

from filings_library.bank_snapshot import (
    _data_version,
    refresh_bank_snapshot,
    stale_bank_snapshots,
    write_bank_snapshot,
)
from filings_library.cas import ContentAddressedStore
from filings_library.models import (
    CompanyTarget,
    DocumentRecord,
    ExtractedSection,
    FormFamily,
    SourceAdapter,
)
from filings_library.service import FilingsService, StaticScopeResolver
from filings_library.store import FilingsStore
from filings_library.targets_client import HubUnavailableError
from filings_library.xlsx_export import build_bank_comps_xlsx


def _seed_bank_company(
    store: FilingsStore,
    source_key: str,
    ticker: str,
    name: str,
) -> None:
    store.upsert_company(CompanyTarget(source_key=source_key, ticker=ticker, name=name))
    store.upsert_financial_observations(
        [
            {
                "source_key": source_key,
                "statement": "pnl",
                "metric_key": "net_interest_income",
                "label": "Net interest income",
                "fiscal_year": 2025,
                "fiscal_period": "FY",
                "period_end": "2025-12-31",
                "duration": "full_year",
                "basis": "reported",
                "value": 500.0,
                "currency": "EUR",
                "tier": 1,
                "source_method": "esef_json",
            },
            {
                "source_key": source_key,
                "statement": "pnl",
                "metric_key": "operating_income",
                "label": "Operating income",
                "fiscal_year": 2025,
                "fiscal_period": "FY",
                "period_end": "2025-12-31",
                "duration": "full_year",
                "basis": "reported",
                "value": 800.0,
                "currency": "EUR",
                "tier": 1,
                "source_method": "esef_json",
            },
            {
                "source_key": source_key,
                "statement": "pnl",
                "metric_key": "operating_expenses",
                "label": "Operating expenses",
                "fiscal_year": 2025,
                "fiscal_period": "FY",
                "period_end": "2025-12-31",
                "duration": "full_year",
                "basis": "reported",
                "value": 400.0,
                "currency": "EUR",
                "tier": 1,
                "source_method": "esef_json",
            },
            {
                "source_key": source_key,
                "statement": "pnl",
                "metric_key": "net_income",
                "label": "Net income",
                "fiscal_year": 2025,
                "fiscal_period": "FY",
                "period_end": "2025-12-31",
                "duration": "full_year",
                "basis": "reported",
                "value": 250.0,
                "currency": "EUR",
                "tier": 1,
                "source_method": "esef_json",
            },
            {
                "source_key": source_key,
                "statement": "bs",
                "metric_key": "stockholders_equity",
                "label": "Shareholders' equity",
                "fiscal_year": 2025,
                "fiscal_period": "FY",
                "period_end": "2025-12-31",
                "duration": "instant",
                "basis": "reported",
                "value": 2000.0,
                "currency": "EUR",
                "tier": 1,
                "source_method": "esef_json",
            },
            {
                "source_key": source_key,
                "statement": "bs",
                "metric_key": "total_assets",
                "label": "Total assets",
                "fiscal_year": 2025,
                "fiscal_period": "FY",
                "period_end": "2025-12-31",
                "duration": "instant",
                "basis": "reported",
                "value": 40000.0,
                "currency": "EUR",
                "tier": 1,
                "source_method": "esef_json",
            },
        ]
    )


def _seed_doc(store: FilingsStore, source_key: str, doc_id: str) -> None:
    store.upsert_document(
        DocumentRecord(
            document_id=doc_id,
            source_key=source_key,
            form_family=FormFamily.ANNUAL_REPORT,
            form_type="ESEF",
            filing_date="2026-03-01",
            period_end="2025-12-31",
            title="Annual Report 2025",
            adapter=SourceAdapter.ESEF_XBRL,
            external_id=f"ext-{doc_id}",
            source_url="https://example.com/report",
            source_sha256="e" * 64,
            source_mime="application/xhtml+xml",
            source_bytes=1234,
        )
    )
    store.replace_sections(
        doc_id,
        [
            ExtractedSection(
                locator="section:notes",
                title="Notes",
                ordinal=1,
                markdown="Initial notes text",
            )
        ],
    )


def test_statements_sync_degraded_stages_for_missing_cas_and_decode(tmp_path: Path) -> None:
    store = FilingsStore(tmp_path / "filings.sqlite3")
    cas = ContentAddressedStore(tmp_path / "cas")
    try:
        # 1. company_facts metadata exists but CAS object is missing (even with no stored obs)
        store.upsert_company(CompanyTarget(source_key="missing-facts", ticker="MF", name="MF"))
        store.upsert_company_facts(
            source_key="missing-facts",
            cik=12345,
            facts_sha256="a" * 64,
        )
        svc = FilingsService(store, cas, StaticScopeResolver({}))
        payload = svc.statements_sync({"missing-facts"}, "missing-facts")
        assert payload.get("degraded_stages") == ["facts_missing_cas"]

        # 1b. company_facts metadata exists and CAS object is corrupt JSON
        store.upsert_company(CompanyTarget(source_key="bad-facts", ticker="BFX", name="BFX"))
        bad_facts_sha = cas.put_bytes(b"{broken-facts-json")
        store.upsert_company_facts(
            source_key="bad-facts",
            cik=67890,
            facts_sha256=bad_facts_sha,
        )
        bad_facts_payload = svc.statements_sync({"bad-facts"}, "bad-facts")
        assert bad_facts_payload.get("degraded_stages") == ["facts_missing_cas"]

        # 2. Clean non-bank / empty company has no degraded_stages
        store.upsert_company(CompanyTarget(source_key="clean-empty", ticker="CE", name="CE"))
        clean_payload = svc.statements_sync({"clean-empty"}, "clean-empty")
        assert not clean_payload.get("degraded_stages")

        # 3. Missing CAS object for filing_statement_trees on a bank
        _seed_bank_company(store, "bank-missing-tree", "BMT", "Bank Missing Tree")
        _seed_doc(store, "bank-missing-tree", "doc-bmt-2025")
        store.upsert_filing_statement_tree(
            document_id="doc-bmt-2025",
            source_key="bank-missing-tree",
            accession="accn-bmt-2025",
            form_type="ESEF",
            filing_date="2026-03-01",
            period_end="2025-12-31",
            tree_sha256="b" * 64,
            statement_kinds=["bs", "pnl"],
        )
        tree_missing = svc.statements_sync(
            {"bank-missing-tree"}, "bank-missing-tree", periodicity="combined", max_periods=8
        )
        assert "statement_tree_missing_cas" in (tree_missing.get("degraded_stages") or [])

        # 4. Corrupt JSON in CAS for filing_statement_trees on a bank
        _seed_bank_company(store, "bank-bad-tree", "BBT", "Bank Bad Tree")
        _seed_doc(store, "bank-bad-tree", "doc-bbt-2025")
        bad_sha = cas.put_bytes(b"{not-valid-json")
        store.upsert_filing_statement_tree(
            document_id="doc-bbt-2025",
            source_key="bank-bad-tree",
            accession="accn-bbt-2025",
            form_type="ESEF",
            filing_date="2026-03-01",
            period_end="2025-12-31",
            tree_sha256=bad_sha,
            statement_kinds=["bs", "pnl"],
        )
        tree_bad = svc.statements_sync(
            {"bank-bad-tree"}, "bank-bad-tree", periodicity="combined", max_periods=8
        )
        assert "statement_tree_decode" in (tree_bad.get("degraded_stages") or [])
    finally:
        store.close()


def test_refresh_bank_snapshot_raises_on_exception_degraded_enrichment_and_missing_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FilingsStore(tmp_path / "filings.sqlite3")
    cas = ContentAddressedStore(tmp_path / "cas")
    try:
        # Case A: Missing CAS tree object causes refresh_bank_snapshot to raise and stay stale
        _seed_bank_company(store, "bank-a", "BNKA", "Bank A")
        _seed_doc(store, "bank-a", "doc-bank-a-2025")
        store.upsert_filing_statement_tree(
            document_id="doc-bank-a-2025",
            source_key="bank-a",
            accession="accn-bank-a-2025",
            form_type="ESEF",
            filing_date="2026-03-01",
            period_end="2025-12-31",
            tree_sha256="c" * 64,
            statement_kinds=["bs", "pnl"],
        )
        with pytest.raises(RuntimeError, match="statement_tree_missing_cas"):
            refresh_bank_snapshot(store, cas, "bank-a")
        assert store.get_meta("bank_snapshot:bank-a") is None
        assert stale_bank_snapshots(store, ["bank-a"]) == ["bank-a"]

        # Case B: Degraded bank enrichment block (exception caught at service.py:853)
        _seed_bank_company(store, "bank-b", "BNKB", "Bank B")
        _seed_doc(store, "bank-b", "doc-bank-b-2025")
        valid_tree_sha = cas.put_bytes(
            json.dumps({"document_id": "doc-bank-b-2025"}).encode("utf-8")
        )
        store.upsert_filing_statement_tree(
            document_id="doc-bank-b-2025",
            source_key="bank-b",
            accession="accn-bank-b-2025",
            form_type="ESEF",
            filing_date="2026-03-01",
            period_end="2025-12-31",
            tree_sha256=valid_tree_sha,
            statement_kinds=["bs", "pnl"],
        )

        import filings_library.statement_stitcher as stitcher_mod

        def _boom(*_args: Any, **_kwargs: Any) -> Any:
            raise ValueError("simulated enrichment failure")

        monkeypatch.setattr(stitcher_mod, "stitch_as_reported_statement", _boom)
        with pytest.raises(RuntimeError, match="bank_tree_enrichment"):
            refresh_bank_snapshot(store, cas, "bank-b")
        assert store.get_meta("bank_snapshot:bank-b") is None
        assert stale_bank_snapshots(store, ["bank-b"]) == ["bank-b"]

        # Clean bank publishes successfully and clears stale_bank_snapshots
        _seed_bank_company(store, "bank-ok", "BNKO", "Bank OK")
        assert refresh_bank_snapshot(store, cas, "bank-ok") is True
        assert stale_bank_snapshots(store, ["bank-ok"]) == []
        saved_ok = json.loads(store.get_meta("bank_snapshot:bank-ok") or "null")
        assert isinstance(saved_ok, dict) and isinstance(saved_ok.get("bank"), dict)

        # Clean non-bank publishes {"bank": null} and clears stale_bank_snapshots
        store.upsert_company(CompanyTarget(source_key="corp-ok", ticker="CORP", name="Corp OK"))
        assert refresh_bank_snapshot(store, cas, "corp-ok") is True
        assert stale_bank_snapshots(store, ["corp-ok"]) == []
        saved_corp = json.loads(store.get_meta("bank_snapshot:corp-ok") or "null")
        assert isinstance(saved_corp, dict) and saved_corp["bank"] is None

        # Case C: Direct statements_sync exception propagates and does not poison snapshot
        _seed_bank_company(store, "bank-c", "BNKC", "Bank C")

        def _raise_statements(*_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("injected statements_sync crash")

        monkeypatch.setattr(FilingsService, "statements_sync", _raise_statements)
        with pytest.raises(RuntimeError, match="injected statements_sync crash"):
            refresh_bank_snapshot(store, cas, "bank-c")
        assert store.get_meta("bank_snapshot:bank-c") is None
        assert stale_bank_snapshots(store, ["bank-c"]) == ["bank-c"]
    finally:
        store.close()


def test_toctou_mutation_during_compute_refuses_snapshot_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FilingsStore(tmp_path / "filings.sqlite3")
    cas = ContentAddressedStore(tmp_path / "cas")
    try:
        _seed_bank_company(store, "race-bank", "RACE", "Race Bank")
        _seed_doc(store, "race-bank", "doc-race-2025")

        # Direct write_bank_snapshot check with stale expected_data_version
        before = _data_version(store, "race-bank")
        store.replace_sections(
            "doc-race-2025",
            [
                ExtractedSection(
                    locator="section:notes",
                    title="Notes",
                    ordinal=1,
                    markdown="Mutated notes text",
                )
            ],
        )
        assert _data_version(store, "race-bank") != before
        wrote = write_bank_snapshot(
            store,
            "race-bank",
            {"source_key": "race-bank", "ticker": "RACE", "name": "Race Bank", "inputs": {}},
            expected_data_version=before,
        )
        assert wrote is False
        assert store.get_meta("bank_snapshot:race-bank") is None
        assert stale_bank_snapshots(store, ["race-bank"]) == ["race-bank"]

        # End-to-end refresh_bank_snapshot TOCTOU race: mutate sections inside compute_bank_line_sync
        orig_compute = FilingsService.compute_bank_line_sync

        def _mutating_compute(self: FilingsService, source_key: str) -> dict[str, Any] | None:
            result = orig_compute(self, source_key)
            store.replace_sections(
                "doc-race-2025",
                [
                    ExtractedSection(
                        locator="section:notes",
                        title="Notes",
                        ordinal=1,
                        markdown="Concurrent mutation during computation",
                    )
                ],
            )
            return result

        monkeypatch.setattr(FilingsService, "compute_bank_line_sync", _mutating_compute)
        published = refresh_bank_snapshot(store, cas, "race-bank")
        assert published is False
        assert store.get_meta("bank_snapshot:race-bank") is None
        assert stale_bank_snapshots(store, ["race-bank"]) == ["race-bank"]
    finally:
        store.close()


class _SplitScopeResolver:
    def __init__(self, followed: set[str], peers: set[str]) -> None:
        self._followed = set(followed)
        self._peers = set(peers)

    async def allowed_source_keys(self, person: str) -> set[str]:
        del person
        return set(self._followed)

    async def peer_source_keys(self, person: str) -> set[str]:
        del person
        return set(self._peers)


class _UnavailableScopeResolver:
    async def allowed_source_keys(self, person: str) -> set[str]:
        del person
        raise HubUnavailableError("hub offline")


@pytest.mark.asyncio
async def test_bank_comparison_report_preserves_good_banks_and_splits_incomplete_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FilingsStore(tmp_path / "filings.sqlite3")
    cas = ContentAddressedStore(tmp_path / "cas")
    try:
        _seed_bank_company(store, "good-followed", "GF", "Good Followed Bank")
        _seed_bank_company(store, "bad-followed", "BF", "Bad Followed Bank")
        _seed_bank_company(store, "good-peer", "GP", "Good Peer Bank")
        _seed_bank_company(store, "bad-peer", "BP", "Bad Peer Bank")

        # Mark bad-followed and bad-peer as degraded via missing statement tree CAS
        for key in ("bad-followed", "bad-peer"):
            _seed_doc(store, key, f"doc-{key}")
            store.upsert_filing_statement_tree(
                document_id=f"doc-{key}",
                source_key=key,
                accession=f"accn-{key}",
                form_type="ESEF",
                filing_date="2026-03-01",
                period_end="2025-12-31",
                tree_sha256="d" * 64,
                statement_kinds=["bs"],
            )

        svc = FilingsService(
            store,
            cas,
            _SplitScopeResolver(
                followed={"good-followed", "bad-followed"},
                peers={"good-peer", "bad-peer"},
            ),
        )
        report = await svc.bank_comparison_report("analyst")
        bank_keys = [b["source_key"] for b in report["banks"]]
        assert bank_keys == ["good-followed", "good-peer"]
        assert {b["source_key"]: b["followed"] for b in report["banks"]} == {
            "good-followed": True,
            "good-peer": False,
        }
        assert report["incomplete_followed"] == ["bad-followed"]
        assert report["incomplete_peers"] == ["bad-peer"]
        assert report["incomplete_keys"] == ["bad-followed", "bad-peer"]

        # Backward-compatible bank_comparison still returns list[dict]
        compat = await svc.bank_comparison("analyst")
        assert isinstance(compat, list)
        assert [b["source_key"] for b in compat] == ["good-followed", "good-peer"]

        # HubUnavailableError still propagates
        offline_svc = FilingsService(store, cas, _UnavailableScopeResolver())
        with pytest.raises(HubUnavailableError):
            await offline_svc.bank_comparison_report("analyst")
    finally:
        store.close()


def test_build_bank_comps_xlsx_appends_incomplete_warning_preserving_positions() -> None:
    payload: dict[str, Any] = {
        "scope": "all",
        "banks": [
            {
                "source_key": "synth-a",
                "ticker": "SYNA",
                "name": "Synth Bank Alpha",
                "followed": True,
                "bs_period": "FY2025",
                "bs_period_end": "2025-12-31",
                "p_to_tbv": 1.20,
                "rotbv_pct": 16.0,
                "pe_ltm": 8.0,
                "implied_coe_pct": 12.5,
                "warn_count": 1,
                "warn_messages": ["2025: Tie-out warning"],
            }
        ],
        "medians": {"p_to_tbv": 1.20, "rotbv_pct": 16.0, "pe_ltm": 8.0, "implied_coe_pct": 12.5},
        "counts": {"p_to_tbv": 1, "rotbv_pct": 1, "pe_ltm": 1, "implied_coe_pct": 1},
    }

    raw_base = build_bank_comps_xlsx(payload)
    raw_warn = build_bank_comps_xlsx(payload, incomplete_banks=["bad-bank", "other-bad"])
    wb_base = openpyxl.load_workbook(io.BytesIO(raw_base), data_only=False)
    wb_warn = openpyxl.load_workbook(io.BytesIO(raw_warn), data_only=False)
    try:
        # Bank Comps sheet cells are identical
        ws_b = wb_base["Bank Comps"]
        ws_w = wb_warn["Bank Comps"]
        assert ws_w["A3"].value == ws_b["A3"].value == "SYNA"
        assert ws_w["D4"].value == ws_b["D4"].value == 1.20
        assert ws_w["D5"].value == ws_b["D5"].value == 1

        # Existing Checks rows stay in identical positions
        chk_b = wb_base["Checks"]
        chk_w = wb_warn["Checks"]
        assert chk_w["A2"].value == chk_b["A2"].value == "SYNA"
        assert chk_w["C2"].value == chk_b["C2"].value == "2025: Tie-out warning"
        assert chk_w.max_row == chk_b.max_row + 1

        last_row_text = " ".join(
            str(chk_w.cell(row=chk_w.max_row, column=c).value or "")
            for c in range(1, chk_w.max_column + 1)
        )
        assert "bad-bank" in last_row_text
        assert "other-bad" in last_row_text
    finally:
        wb_base.close()
        wb_warn.close()


def test_bank_comps_ui_renders_scope_relevant_incomplete_warning_including_empty_state() -> None:
    app_js = (
        Path(__file__).resolve().parents[2]
        / "src"
        / "filings_library"
        / "web_static"
        / "assets"
        / "app.js"
    )
    script = f"""
import assert from "node:assert/strict";
globalThis.window = {{ location: {{ origin: "http://localhost", pathname: "/", search: "" }}, addEventListener() {{}} }};
globalThis.document = {{
  getElementById() {{ return null; }},
  querySelector() {{ return null; }},
  querySelectorAll() {{ return []; }},
  addEventListener() {{}},
  body: {{ classList: {{ add() {{}}, remove() {{}}, toggle() {{}} }} }},
}};
globalThis.localStorage = {{ getItem() {{ return null; }}, setItem() {{}} }};
globalThis.matchMedia = () => ({{ matches: false, addEventListener() {{}} }});

const app = await import({json.dumps(app_js.as_uri())});

const data = {{
  banks: [
    {{ source_key: "alpha", ticker: "ALPH", name: "Alpha Bank", followed: true, p_to_tbv: 1.2, rotbv_pct: 15.0 }},
    {{ source_key: "beta", ticker: "BETA", name: "Beta Bank", followed: false, p_to_tbv: 1.4, rotbv_pct: 17.0 }},
  ],
  medians: {{ p_to_tbv: 1.3 }},
  counts: {{ p_to_tbv: 2 }},
  medians_followed: {{ p_to_tbv: 1.2 }},
  counts_followed: {{ p_to_tbv: 1 }},
  incomplete_followed: [],
  incomplete_peers: ["peer-bad<x>"],
  incomplete_keys: ["peer-bad<x>"],
}};

// scope=all shows peer failure and escapes HTML
const allHtml = app.renderBankCompsPaneHtml({{ data, scope: "all" }});
assert.ok(allHtml.includes("peer-bad&lt;x&gt;"), "all scope must render incomplete_keys escaped");
assert.ok(!allHtml.includes("peer-bad<x>"), "incomplete keys must be HTML escaped");

// scope=followed hides peer-only failure
const folCleanHtml = app.renderBankCompsPaneHtml({{ data, scope: "followed" }});
assert.ok(!folCleanHtml.includes("peer-bad"), "followed scope must ignore peer-only failures");

// scope=followed shows followed failure
const folWarnHtml = app.renderBankCompsPaneHtml({{
  data: {{ ...data, incomplete_followed: ["own-bad"], incomplete_keys: ["own-bad", "peer-bad<x>"] }},
  scope: "followed",
}});
assert.ok(folWarnHtml.includes("own-bad"), "followed scope must show incomplete_followed");
assert.ok(!folWarnHtml.includes("peer-bad"), "followed scope must not show peer failures");

// Empty-table state when all banks failed still renders warning
const emptyHtml = app.renderBankCompsPaneHtml({{
  data: {{ banks: [], incomplete_followed: ["all-failed"], incomplete_peers: [], incomplete_keys: ["all-failed"] }},
  scope: "all",
}});
assert.ok(emptyHtml.includes("all-failed"), "empty-table state must still render incomplete coverage warning");

// Followed-only scope when ALL followed banks failed and a healthy peer survives must NOT leak peer
const folAllFailedHtml = app.renderBankCompsPaneHtml({{
  data: {{
    banks: [
      {{ source_key: "beta", ticker: "BETA", name: "Beta Peer Bank", followed: false, p_to_tbv: 1.4, rotbv_pct: 17.0 }},
    ],
    medians: {{ p_to_tbv: 1.4 }},
    counts: {{ p_to_tbv: 1 }},
    medians_followed: {{}},
    counts_followed: {{}},
    incomplete_followed: ["own-failed"],
    incomplete_peers: [],
    incomplete_keys: ["own-failed"],
  }},
  scope: "followed",
}});
assert.ok(!folAllFailedHtml.includes("Beta Peer Bank"), "followed scope must never render peer banks when all followed banks failed");
assert.ok(folAllFailedHtml.includes('/api/banks/comps/export/xlsx?scope=followed'), "followed scope must keep followed export URL");
assert.ok(folAllFailedHtml.includes("own-failed"), "followed scope must surface incomplete_followed warning");
assert.ok(folAllFailedHtml.includes('data-comps-scope="all"'), "followed empty state with peers must preserve scope toggle to return to All");
"""
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", script], capture_output=True, text=True
    )
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"


@pytest.mark.asyncio
async def test_failed_refresh_after_missing_facts_cas_preserves_snapshot_and_surfaces_incomplete(
    tmp_path: Path,
) -> None:
    """Loss of facts CAS object after a healthy snapshot must surface incomplete_keys until fixed."""
    store = FilingsStore(tmp_path / "filings.sqlite3")
    cas = ContentAddressedStore(tmp_path / "cas")
    try:
        _seed_bank_company(store, "bank-cas", "BCAS", "Bank CAS")
        facts_bytes = json.dumps({"facts": {}}).encode("utf-8")
        facts_sha = cas.put_bytes(facts_bytes)
        store.upsert_company_facts(source_key="bank-cas", cik=55555, facts_sha256=facts_sha)

        # Initial healthy refresh succeeds and produces clean report.
        assert refresh_bank_snapshot(store, cas, "bank-cas") is True
        saved_before = store.get_meta("bank_snapshot:bank-cas")
        assert saved_before is not None

        svc = FilingsService(store, cas, _SplitScopeResolver(followed={"bank-cas"}, peers=set()))
        report_ok = await svc.bank_comparison_report("alice")
        assert [b["source_key"] for b in report_ok["banks"]] == ["bank-cas"]
        assert report_ok["incomplete_keys"] == []

        # Simulate loss of the facts CAS blob without changing SQLite _data_version.
        cas_obj_path = cas.path_for(facts_sha)
        cas_obj_path.unlink()
        assert not cas.has(facts_sha)

        with pytest.raises(RuntimeError, match="facts_missing_cas"):
            refresh_bank_snapshot(store, cas, "bank-cas")

        # Last good snapshot row is preserved untouched, yet bank is stale and reported incomplete.
        assert store.get_meta("bank_snapshot:bank-cas") == saved_before
        assert store.get_meta("bank_snapshot_error:bank-cas") is not None
        assert stale_bank_snapshots(store, ["bank-cas"]) == ["bank-cas"]

        report_degraded = await svc.bank_comparison_report("alice")
        assert report_degraded["incomplete_keys"] == ["bank-cas"]
        assert report_degraded["incomplete_followed"] == ["bank-cas"]

        # Once the CAS object is restored and refresh succeeds, degraded state clears.
        assert cas.put_bytes(facts_bytes) == facts_sha
        assert refresh_bank_snapshot(store, cas, "bank-cas") is True
        assert store.get_meta("bank_snapshot_error:bank-cas") is None
        assert stale_bank_snapshots(store, ["bank-cas"]) == []
        report_recovered = await svc.bank_comparison_report("alice")
        assert [b["source_key"] for b in report_recovered["banks"]] == ["bank-cas"]
        assert report_recovered["incomplete_keys"] == []
    finally:
        store.close()
