"""Tests for agentic metadata normalization and bounded overdue-filings gap hunter."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from earnings_watch.gap_hunt import hunt_overdue_filing_gaps, normalize_unmatched_filings_metadata
from earnings_watch.llm.runner import NotStarted
from earnings_watch.model.sources import Source
from earnings_watch.store.database import Catalogue, initialize
from filings_library.models import (
    CompanyTarget,
    DocumentRecord,
    ExtractedSection,
    FormFamily,
    SourceAdapter,
)
from filings_library.store import FilingsStore


def _make_source(
    key: str = "alpha",
    ticker: str = "ALP",
    *,
    results_url: str | None = None,
    render_mode: str | None = None,
) -> Source:
    return Source.model_validate(
        {
            "key": key,
            "issuer": "Alpha Corp",
            "ticker": ticker,
            "name": "Alpha Corp",
            "calendar_url": "https://ir.alpha.example/calendar",
            "results_url": results_url,
            "render_mode": render_mode,
            "fetch": "plain",
            "fy_end_month": 12,
            "period_scheme": "calendar-q",
        }
    )


def _write_capture(research_config: Path, *, url: str, text: str, links: list[str]) -> None:
    cfg = json.loads(research_config.read_text(encoding="utf-8"))
    cap_dir = Path(cfg["directory"])
    cap_dir.mkdir(parents=True, exist_ok=True)
    record = {
        "url": url,
        "text": text,
        "links": [{"url": u, "text": ""} for u in links],
    }
    (cap_dir / f"cap_{abs(hash(url))}.json").write_text(json.dumps(record), encoding="utf-8")


@pytest.mark.asyncio
async def test_normalize_unmatched_filings_metadata_uses_json_kind_and_respects_budget(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "filings.sqlite3"
    store = FilingsStore(db_path)
    store.upsert_company(CompanyTarget(source_key="alpha", ticker="ALP", name="Alpha Corp"))
    store.upsert_document(
        DocumentRecord(
            document_id="doc-unmatched",
            source_key="alpha",
            adapter=SourceAdapter.EARNINGS_WATCH,
            external_id="ext-1",
            form_type="results_release",
            form_family=FormFamily.RESULTS_RELEASE,
            title="Financial Release",
            filing_date="undated",
            period_end=None,
            source_url="https://ir.alpha.example/release.pdf",
            source_sha256="b" * 64,
            source_mime="application/pdf",
            source_bytes=123,
        )
    )
    store.replace_sections(
        "doc-unmatched",
        [
            ExtractedSection(
                locator="page:1",
                title="Page 1",
                ordinal=1,
                markdown=(" " * 2500) + "Table of Contents\n\n",
            ),
            ExtractedSection(
                locator="page:2",
                title="Page 2",
                ordinal=2,
                markdown="Alpha Corp reports Q3 2026 results on October 28, 2026.",
            ),
        ],
    )
    store.close()

    seen_tasks: list[object] = []

    class _FakeRunner:
        remaining = 5

        async def run(self, task, *, research_config=None):
            seen_tasks.append(task)
            self.remaining -= 1
            payload = json.loads(task.prompt)
            assert "Q3 2026 results on October 28, 2026" in payload["page_1_excerpt"]
            return SimpleNamespace(parsed={"fiscal_period": "2026Q3", "filing_date": "2026-10-28"})

    res = await normalize_unmatched_filings_metadata(
        db_path,
        [_make_source()],
        _FakeRunner(),  # type: ignore[arg-type]
        today=date(2026, 11, 29),
    )
    assert res["updated"] == 1
    assert len(seen_tasks) == 1
    assert getattr(seen_tasks[0], "kind") == "json"
    assert getattr(seen_tasks[0], "max_turns") == 1

    verify_store = FilingsStore.open_readonly(db_path)
    row = verify_store.conn.execute(
        "SELECT fiscal_period, filing_date FROM documents WHERE document_id = 'doc-unmatched'"
    ).fetchone()
    assert row is not None
    assert row["fiscal_period"] == "2026Q3"
    assert row["filing_date"] == "2026-10-28"
    verify_store.close()


@pytest.mark.asyncio
async def test_hunt_overdue_filing_gaps_requires_capture_corroboration_and_valid_source(
    tmp_path: Path,
) -> None:
    edb = tmp_path / "earnings.db"
    initialize(edb)
    cat = Catalogue(edb)
    src = _make_source(results_url="https://ir.alpha.example/existing-results")
    cat.put_source(src)

    fdb = tmp_path / "filings.sqlite3"
    fstore = FilingsStore(fdb)
    fstore.upsert_company(CompanyTarget(source_key="alpha", ticker="ALP", name="Alpha Corp"))
    # Seed 2024 + 2025Q1-Q3 so remaining overdue gaps fit in one 6-gap hunt batch
    for doc_id, fam, pe in (
        ("d24fy", FormFamily.ANNUAL_REPORT, "2024-12-31"),
        ("d24q1", FormFamily.RESULTS_RELEASE, "2024-03-31"),
        ("d24q2", FormFamily.RESULTS_RELEASE, "2024-06-30"),
        ("d24q3", FormFamily.RESULTS_RELEASE, "2024-09-30"),
        ("d25q1", FormFamily.RESULTS_RELEASE, "2025-03-31"),
        ("d25q2", FormFamily.RESULTS_RELEASE, "2025-06-30"),
        ("d25q3", FormFamily.RESULTS_RELEASE, "2025-09-30"),
    ):
        fstore.upsert_document(
            DocumentRecord(
                document_id=doc_id,
                source_key="alpha",
                adapter=SourceAdapter.SEC_EDGAR,
                external_id=doc_id,
                form_type="10-Q" if fam != FormFamily.ANNUAL_REPORT else "10-K",
                form_family=fam,
                title=f"Alpha {doc_id}",
                filing_date=pe,
                period_end=pe,
                source_url=f"https://ir.alpha.example/{doc_id}.pdf",
                source_sha256="a" * 64,
                source_mime="application/pdf",
                source_bytes=100,
            )
        )
    fstore.close()

    calls = 0

    class _FakeRunner:
        remaining = 5

        async def run(self, task, *, research_config=None):
            nonlocal calls
            calls += 1
            assert research_config is not None
            # Write genuine captured official page with specific links and quote text
            _write_capture(
                research_config,
                url="https://ir.alpha.example/financial-reports",
                text=(
                    "Financial Reports Archive. Download Annual Report 2025 PDF. "
                    "Alpha Corp reports semi-annually only and does not publish Q1 results."
                ),
                links=[
                    "https://ir.alpha.example/media/2025-annual-report.pdf",
                    "https://cdn.alpha-files.example.net/2026-q2-deck.pdf",
                    "https://ir.alpha.example/financial-reports",
                    "https://newsroom.alpha.example/blog-post",
                ],
            )
            return SimpleNamespace(
                parsed={
                    "found_assets": [
                        {
                            # Corroborated direct link from captured official page -> ACCEPTED
                            "url": "https://ir.alpha.example/media/2025-annual-report.pdf",
                            "category": "annual_report",
                            "fiscal_period": "2025FY",
                            "title": "Alpha Corp Annual Report 2025",
                            "published_date": "2026-03-10",
                            "evidence_url": "https://ir.alpha.example/financial-reports",
                            "evidence": "Annual Report 2025 PDF",
                        },
                        {
                            # Presentation linked from captured page -> ACCEPTED as asset,
                            # but must NOT satisfy periodic_results slot for pending_ingest
                            "url": "https://cdn.alpha-files.example.net/2026-q2-deck.pdf",
                            "category": "presentation",
                            "fiscal_period": "2026Q2",
                            "title": "Q2 2026 Presentation",
                            "published_date": "2026-08-05",
                            "evidence_url": "https://ir.alpha.example/financial-reports",
                            "evidence": "Q2 2026 Presentation",
                        },
                        {
                            # Uncorroborated URL on shared CDN (not in capture links) -> REJECTED
                            "url": "https://bucket.shared-cdn.example.net/attacker/fake-2026q3.pdf",
                            "category": "results_release",
                            "fiscal_period": "2026Q3",
                            "title": "Injected S3 File",
                            "published_date": "2026-11-01",
                            "evidence_url": "https://ir.alpha.example/financial-reports",
                            "evidence": "injected",
                        },
                        {
                            # Empty evidence_url -> REJECTED (no fallback to calendar_url)
                            "url": "https://ir.alpha.example/unlinked.pdf",
                            "category": "results_release",
                            "fiscal_period": "2026Q3",
                            "title": "Hallucinated Link",
                            "published_date": "2026-11-01",
                            "evidence_url": "",
                            "evidence": "",
                        },
                    ],
                    "not_published": [
                        {
                            # Verbatim quote present in captured official page -> ACCEPTED
                            "fiscal_period": "2026Q1",
                            "slot": "periodic_results",
                            "evidence_url": "https://ir.alpha.example/financial-reports",
                            "evidence": "Alpha Corp reports semi-annually only",
                        },
                        {
                            # Spoofed quote NOT in captured page text -> REJECTED
                            "fiscal_period": "2026Q3",
                            "slot": "periodic_results",
                            "evidence_url": "https://ir.alpha.example/financial-reports",
                            "evidence": "We never publish Q3 filings anywhere",
                        },
                    ],
                    "updated_hub_urls": {
                        # Existing results_url must NOT be overwritten
                        "results_url": "https://ir.alpha.example/financial-reports",
                        # Consumer newsroom subdomain must be rejected
                        "presentations_url": "https://newsroom.alpha.example/blog-post",
                        # Missing archive_url corroborated in capture -> ACCEPTED
                        "archive_url": "https://ir.alpha.example/financial-reports",
                        # Invalid render_mode "plain" must be ignored (only "browser"/"http" allowed)
                        "render_mode": "plain",
                    },
                }
            )

    res1 = await hunt_overdue_filing_gaps(
        cat,
        [src],
        _FakeRunner(),  # type: ignore[arg-type]
        filings_db=fdb,
        max_hunts=5,
        today=date(2026, 11, 29),
    )
    assert res1["hunts_run"] == 1
    assert res1["assets_added"] == 2
    assert res1["verdicts_recorded"] == 1
    assert res1["hubs_updated"] == 1

    # Only corroborated assets landed in ir_assets
    assets = cat.ir_assets("alpha")
    assert sorted(a["url"] for a in assets) == [
        "https://cdn.alpha-files.example.net/2026-q2-deck.pdf",
        "https://ir.alpha.example/media/2025-annual-report.pdf",
    ]

    # Source remains valid when reloaded via catalogue.sources() (no "plain" corruption)
    updated_src = next(s for s in cat.sources() if s.key == "alpha")
    assert updated_src.archive_url == "https://ir.alpha.example/financial-reports"
    assert updated_src.results_url == "https://ir.alpha.example/existing-results"
    assert updated_src.presentations_url is None
    assert updated_src.render_mode is None

    # Check slot-aware verdicts: 2025FY annual_report -> pending_ingest;
    # 2026Q2 periodic_results (only got a presentation) -> retry_cooldown;
    # 2026Q1 periodic_results -> not_published
    vmap = {(v["fiscal_period"], v["slot"]): v["status"] for v in cat.coverage_verdicts("alpha")}
    assert vmap[("2025FY", "annual_report")] == "pending_ingest"
    assert vmap[("2026Q1", "periodic_results")] == "not_published"
    if ("2026Q2", "periodic_results") in vmap:
        assert vmap[("2026Q2", "periodic_results")] == "retry_cooldown"

    # Second immediate run respects cooldowns + not_published verdicts -> 0 hunts
    res2 = await hunt_overdue_filing_gaps(
        cat,
        [src],
        _FakeRunner(),  # type: ignore[arg-type]
        filings_db=fdb,
        max_hunts=5,
        today=date(2026, 11, 29),
    )
    assert res2["hunts_run"] == 0
    assert calls == 1


@pytest.mark.asyncio
async def test_hunt_overdue_filing_gaps_sets_cooldown_on_error_and_breaks_on_not_started(
    tmp_path: Path,
) -> None:
    edb = tmp_path / "earnings.db"
    initialize(edb)
    cat = Catalogue(edb)
    s1 = _make_source("alpha", "ALP")
    s2 = _make_source("beta", "BET")
    cat.put_source(s1)
    cat.put_source(s2)

    fdb = tmp_path / "filings.sqlite3"
    fstore = FilingsStore(fdb)
    fstore.upsert_company(CompanyTarget(source_key="alpha", ticker="ALP", name="Alpha Corp"))
    fstore.upsert_company(CompanyTarget(source_key="beta", ticker="BET", name="Beta Corp"))
    fstore.close()

    # 1) Runtime error on alpha writes retry_cooldown for alpha, then NotStarted on beta breaks cleanly
    attempts: list[str] = []

    class _FailingRunner:
        remaining = 5

        async def run(self, task, *, research_config=None):
            payload = json.loads(task.prompt)
            attempts.append(payload["ticker"])
            if payload["ticker"] == "ALP":
                raise RuntimeError("transient failure")
            raise NotStarted("model call budget exhausted")

    res = await hunt_overdue_filing_gaps(
        cat,
        [s1, s2],
        _FailingRunner(),  # type: ignore[arg-type]
        filings_db=fdb,
        max_hunts=5,
        today=date(2026, 11, 29),
    )
    assert attempts == ["ALP", "BET"]
    assert len(res["errors"]) == 2
    # Alpha got retry_cooldown so it won't spin; Beta (NotStarted) did NOT get cooled down
    assert len(cat.coverage_verdicts("alpha")) > 0
    assert len(cat.coverage_verdicts("beta")) == 0


@pytest.mark.asyncio
async def test_hunt_overdue_filing_gaps_merges_multiple_captures_for_same_spa_url(
    tmp_path: Path,
) -> None:
    edb = tmp_path / "earnings.db"
    initialize(edb)
    cat = Catalogue(edb)
    src = _make_source("alpha", "ALP", results_url="https://ir.alpha.example/financial-results")
    cat.put_source(src)

    fdb = tmp_path / "filings.sqlite3"
    fstore = FilingsStore(fdb)
    fstore.upsert_company(CompanyTarget(source_key="alpha", ticker="ALP", name="Alpha Corp"))
    for doc_id, fam, pe in (
        ("d25fy", FormFamily.ANNUAL_REPORT, "2025-12-31"),
        ("d24fy", FormFamily.ANNUAL_REPORT, "2024-12-31"),
        ("d24q1", FormFamily.RESULTS_RELEASE, "2024-03-31"),
        ("d24q2", FormFamily.RESULTS_RELEASE, "2024-06-30"),
        ("d24q3", FormFamily.RESULTS_RELEASE, "2024-09-30"),
    ):
        fstore.upsert_document(
            DocumentRecord(
                document_id=doc_id,
                source_key="alpha",
                adapter=SourceAdapter.SEC_EDGAR,
                external_id=doc_id,
                form_type="10-Q" if fam != FormFamily.ANNUAL_REPORT else "10-K",
                form_family=fam,
                title=f"Alpha {doc_id}",
                filing_date=pe,
                period_end=pe,
                source_url=f"https://ir.alpha.example/{doc_id}.pdf",
                source_sha256="c" * 64,
                source_mime="application/pdf",
                source_bytes=100,
            )
        )
    fstore.close()

    spa_url = "https://ir.alpha.example/financial-results"

    class _SpaRunner:
        remaining = 5

        async def run(self, task, *, research_config=None):
            assert research_config is not None
            cfg = json.loads(research_config.read_text(encoding="utf-8"))
            cap_dir = Path(cfg["directory"])
            cap_dir.mkdir(parents=True, exist_ok=True)
            # Two separate captures from the exact same SPA URL (e.g. Page 1 and Page 2 / 2025 tab)
            (cap_dir / "cap_page1.json").write_text(
                json.dumps(
                    {
                        "url": spa_url,
                        "text": "2025 Q3 Financial Results. Alpha Corp does not publish Q1 results.",
                        "links": [
                            {"url": "https://ir.alpha.example/docs/2025-q3.pdf", "title": "Q3 2025"}
                        ],
                    }
                ),
                encoding="utf-8",
            )
            (cap_dir / "cap_page2.json").write_text(
                json.dumps(
                    {
                        "url": spa_url,
                        "text": "2025 Q2 Interim Financial Results.",
                        "links": [
                            {"url": "https://ir.alpha.example/docs/2025-q2.pdf", "title": "Q2 2025"}
                        ],
                    }
                ),
                encoding="utf-8",
            )
            return SimpleNamespace(
                parsed={
                    "found_assets": [
                        {
                            "url": "https://ir.alpha.example/docs/2025-q3.pdf",
                            "category": "quarterly_report",
                            "fiscal_period": "2025Q3",
                            "title": "Q3 2025 Results",
                            "published_date": "2025-11-05",
                            "evidence_url": spa_url,
                            "evidence": "2025 Q3 Financial Results",
                        },
                        {
                            "url": "https://ir.alpha.example/docs/2025-q2.pdf",
                            "category": "interim_report",
                            "fiscal_period": "2025Q2",
                            "title": "Q2 2025 Results",
                            "published_date": "2025-08-05",
                            "evidence_url": spa_url,
                            "evidence": "2025 Q2 Interim Financial Results",
                        },
                    ],
                    "not_published": [
                        {
                            "fiscal_period": "2025Q1",
                            "slot": "periodic_results",
                            "evidence_url": spa_url,
                            "evidence": "Alpha Corp does not publish Q1 results",
                        }
                    ],
                }
            )

    res = await hunt_overdue_filing_gaps(
        cat,
        [src],
        _SpaRunner(),  # type: ignore[arg-type]
        filings_db=fdb,
        max_hunts=5,
        today=date(2026, 11, 29),
    )
    assert res["assets_added"] == 2
    assert res["verdicts_recorded"] == 1
    assert sorted(a["url"] for a in cat.ir_assets("alpha")) == [
        "https://ir.alpha.example/docs/2025-q2.pdf",
        "https://ir.alpha.example/docs/2025-q3.pdf",
    ]


def test_prioritize_research_links_surfaces_pdfs_past_index_100_and_validates_actions() -> None:
    from earnings_watch.llm.research_server import prioritize_research_links, validate_page_actions

    nav_links = [
        {"url": f"https://ir.alpha.example/nav/item-{i}", "title": f"Nav {i}"} for i in range(250)
    ]
    doc_links = [
        {"url": "https://ir.alpha.example/globalassets/2025-q3.pdf", "title": ""},
        {"url": "https://ir.alpha.example/globalassets/2025-q3.pdf", "title": "Q3 2025 Report"},
        {
            "url": "https://ir.alpha.example/resource/blob/123/factsheet-2025.xlsx",
            "title": "Factsheet",
        },
        {"url": "https://ir.alpha.example/-/jssmedia/Files/Statements-30-06-2025.pdf", "title": ""},
    ]
    ranked = prioritize_research_links(nav_links + doc_links, limit=100)
    assert len(ranked) == 100
    top_urls = [item["url"] for item in ranked[:3]]
    assert top_urls == [
        "https://ir.alpha.example/globalassets/2025-q3.pdf",
        "https://ir.alpha.example/resource/blob/123/factsheet-2025.xlsx",
        "https://ir.alpha.example/-/jssmedia/Files/Statements-30-06-2025.pdf",
    ]
    # Non-empty title upgrades earlier empty-title duplicate
    assert ranked[0]["title"] == "Q3 2025 Report"

    assert validate_page_actions(None) == []
    assert validate_page_actions(["  click 2025 ", "click page 2"]) == [
        "click 2025",
        "click page 2",
    ]
    with pytest.raises(ValueError, match="at most 4"):
        validate_page_actions(["a", "b", "c", "d", "e"])
    with pytest.raises(ValueError, match="1..160"):
        validate_page_actions(["x" * 161])
    with pytest.raises(ValueError, match="1..160"):
        validate_page_actions(["   "])
