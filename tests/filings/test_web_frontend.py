"""Node.js unit tests for pure frontend helpers exported by filings_library/web_static/assets/app.js."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

APP_JS = (
    Path(__file__).resolve().parents[2]
    / "src"
    / "filings_library"
    / "web_static"
    / "assets"
    / "app.js"
)


def _run_node(script: str) -> str:
    wrapped = (
        f"import * as app from {json.dumps(APP_JS.as_uri())};\n"
        "import assert from 'node:assert/strict';\n"
        f"{script}\n"
    )
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", wrapped],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, (
        f"node failed (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )
    return proc.stdout


def test_app_js_syntax_check() -> None:
    proc = subprocess.run(
        ["node", "--check", str(APP_JS)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_render_markdown_headings_lists_links_and_comments() -> None:
    _run_node(
        """
        const md = [
          "<!-- page: 1 -->",
          "## Item 1A. Risk Factors",
          "",
          "#### Sub-heading Level 4",
          "##### Sub-heading Level 5",
          "###### Sub-heading Level 6",
          "",
          "1. First ordered item with [SEC Filing](https://www.sec.gov/ix?doc=/a.htm)",
          "2. Second item with [Bad JS](javascript:alert(1)) and [Insecure](http://example.com)",
          "",
          "<!-- page: 2 -->",
          "- Bullet **bold** and `code`",
        ].join("\\n");

        const html = app.renderMarkdown(md, "ordered", "Item 1A. Risk Factors");

        // HTML page comments stripped
        assert.ok(!html.includes("<!--"), "page comments should be stripped");
        assert.ok(!html.includes("page: 1"), "page comment text should be stripped");

        // Duplicate leading heading matching sectionTitle suppressed
        assert.ok(!html.includes("<h2>Item 1A. Risk Factors</h2>"), "duplicate leading heading should be suppressed");

        // h4-h6 rendered
        assert.ok(html.includes("<h4>Sub-heading Level 4</h4>"));
        assert.ok(html.includes("<h5>Sub-heading Level 5</h5>"));
        assert.ok(html.includes("<h6>Sub-heading Level 6</h6>"));

        // Ordered list + query highlight
        assert.ok(html.includes("<ol><li>"));
        assert.ok(html.includes('<mark class="hit">ordered</mark>'));

        // Safe https link rendered, javascript: and http: links rejected to plain escaped text
        assert.ok(
          html.includes('<a href="https://www.sec.gov/ix?doc=/a.htm" target="_blank" rel="noopener noreferrer">SEC Filing</a>')
        );
        assert.ok(!html.includes("javascript:"), "javascript: URL must never appear");
        assert.ok(!html.includes("http://example.com"), "non-https URL must not become an anchor");
        assert.ok(html.includes("Bad JS"), "rejected link label should remain as plain text");
        assert.ok(html.includes("Insecure"), "rejected http link label should remain as plain text");

        // Bullet list + inline bold/code preserved
        assert.ok(html.includes("<ul><li>Bullet <strong>bold</strong> and <code class=\\"mono\\">code</code></li></ul>"));
        """
    )


def test_render_markdown_keeps_non_matching_leading_heading() -> None:
    _run_node(
        """
        const html = app.renderMarkdown("## Executive Summary\\n\\nParagraph text.", "", "Item 7. MD&A");
        assert.ok(html.includes("<h2>Executive Summary</h2>"));
        assert.ok(html.includes("<p>Paragraph text.</p>"));
        """
    )


def test_choose_initial_section_skips_untitled_cover_page() -> None:
    _run_node(
        """
        const outline = [
          { locator: "section:document", title: "", hit_count: 0 },
          { locator: "item:1", title: "Item 1. Business", hit_count: 0 },
          { locator: "item:1a", title: "Item 1A. Risk Factors", hit_count: 4 },
        ];
        assert.equal(app.chooseInitialSection(outline, ""), "item:1");
        assert.equal(app.chooseInitialSection(outline, "risk"), "item:1a");

        // Untitled with title === "section:document" also skipped
        const outline2 = [
          { locator: "section:document", title: "section:document", hit_count: 0 },
          { locator: "page:2", title: "Page 2", hit_count: 0 },
        ];
        assert.equal(app.chooseInitialSection(outline2, ""), "page:2");

        // Single section or titled section:document is kept
        assert.equal(app.chooseInitialSection([{ locator: "section:document", title: "", hit_count: 0 }], ""), "section:document");
        assert.equal(
          app.chooseInitialSection([
            { locator: "section:document", title: "Annual Report", hit_count: 0 },
            { locator: "page:2", title: "Page 2", hit_count: 0 },
          ], ""),
          "section:document"
        );
        assert.equal(app.chooseInitialSection([], ""), "");
        """
    )


def test_resolve_spa_base_on_document_routes_and_placeholders() -> None:
    _run_node(
        """
        assert.equal(app.resolveSpaBase("/filings", "/d/doc-123"), "/filings");
        assert.equal(app.resolveSpaBase("/filings/", "/d/doc-123"), "/filings");
        assert.equal(app.resolveSpaBase("/", "/d/doc-123"), "/");
        assert.equal(app.resolveSpaBase("{{SPA_BASE}}", "/filings"), "/filings");
        assert.equal(app.resolveSpaBase("{{SPA_BASE}}", "/d/doc-123"), "/");
        assert.equal(app.resolveSpaBase("", "/filings?company=nvda"), "/filings");
        assert.equal(app.resolveSpaBase(undefined, "/"), "/");
        """
    )


def test_is_safe_https_url() -> None:
    _run_node(
        """
        assert.equal(app.isSafeHttpsUrl("https://www.sec.gov/Archives/edgar/data/1/a.htm"), true);
        assert.equal(app.isSafeHttpsUrl("http://www.sec.gov/a.htm"), false);
        assert.equal(app.isSafeHttpsUrl("javascript:alert(1)"), false);
        assert.equal(app.isSafeHttpsUrl("https://example.com/a#frag"), false);
        assert.equal(app.isSafeHttpsUrl("https://" + "u" + ":" + "p" + "@example.com/a"), false);
        assert.equal(app.isSafeHttpsUrl("https://example.com/a b"), false);
        assert.equal(app.isSafeHttpsUrl(null), false);
        """
    )


def test_build_family_pills_and_labels_and_comparable() -> None:
    _run_node(
        """
        const all14 = [
          "annual_report",
          "quarterly_report",
          "interim_report",
          "results_release",
          "financial_statements",
          "current_report",
          "proxy",
          "transcript",
          "presentation",
          "databook",
          "webcast",
          "offering",
          "circular",
          "other",
        ];
        for (const fam of all14) {
          const lbl = app.formatFamilyLabel(fam);
          assert.ok(lbl && lbl.length > 0, `missing label for ${fam}`);
        }

        const docs = [
          { form_family: "current_report" },
          { form_family: "current_report" },
          { form_family: "current_report" },
          { form_family: "transcript" },
          { form_family: "transcript" },
          { form_family: "webcast" },
        ];
        const pills = app.buildFamilyPills(docs);
        assert.deepEqual(pills, [
          { key: "", label: "All", count: 6 },
          { key: "current_report", label: "Current", count: 3 },
          { key: "transcript", label: "Transcript", count: 2 },
          { key: "webcast", label: "Webcast", count: 1 },
        ]);

        assert.equal(app.isComparableFamily("annual_report"), true);
        assert.equal(app.isComparableFamily("quarterly_report"), true);
        assert.equal(app.isComparableFamily("interim_report"), true);
        assert.equal(app.isComparableFamily("current_report"), false);
        assert.equal(app.isComparableFamily("transcript"), false);
        assert.equal(app.isComparableFamily("webcast"), false);
        """
    )


def test_mobile_css_unlocks_page_scroll_for_matrix_and_reader() -> None:
    css_path = Path(__file__).resolve().parents[2] / "src/filings_library/web_static/assets/app.css"
    css = css_path.read_text(encoding="utf-8")
    mobile_idx = css.index("@media (max-width: 860px)")
    mobile_block = css[mobile_idx:]
    assert ".app-shell { height: auto; min-height: 100dvh; overflow: visible; }" in mobile_block
    assert ".main-content { overflow: visible; }" in mobile_block
    assert (
        ".companies-layout { display: flex; flex-direction: column; height: auto; }" in mobile_block
    )
    assert ".matrix-pane, .xbrl-page { overflow-y: visible;" in mobile_block
    assert ".filing-table-wrap { overflow-x: auto;" in mobile_block


def test_api_get_deduplicates_concurrent_401_login_redirects() -> None:
    _run_node(
        """
        const navigations = [];
        globalThis.window = {
          location: {
            pathname: "/filings",
            search: "?company=AAPL&q=private",
            set href(val) { navigations.push(val); },
          },
        };
        globalThis.fetch = async () => ({ status: 401, ok: false });

        const results = await Promise.allSettled([
          app.apiGet("/api/me"),
          app.apiGet("/api/companies"),
        ]);
        assert.equal(results.every((r) => r.status === "rejected"), true);
        assert.deepEqual(navigations, ["/connections/login?automatic=1&next=%2Ffilings%3Fcompany%3DAAPL"]);
        """
    )


def test_render_company_news_html_sections_gist_external_and_mentions_drawer() -> None:
    _run_node(
        """
        const html = app.renderCompanyNewsHtml({
          news_archive_available: true,
          articles: [
            {
              id: "ft:2026/11/28/archived-verified",
              provider: "ft",
              url: "https://news.example.com/archived-verified",
              headline: "Archived Verified Story",
              published: "2026-11-28T10:00:00Z",
              word_count: 840,
              gist: "Prominent brief gist summary.",
              snippet: "Raw fallback snippet.",
              verified: true,
              has_full_text: true,
            },
            {
              id: null,
              provider: "bloomberg",
              url: "https://news.example.com/unarchived-brief",
              headline: "Unarchived Brief Link",
              published: "2026-11-29T08:00:00Z",
              gist: "External brief summary.",
              verified: true,
              has_full_text: false,
            },
            {
              id: null,
              provider: "other",
              url: "javascript:alert(1)",
              headline: "Unsafe URL Item",
              published: "2026-11-29T07:00:00Z",
              verified: false,
              has_full_text: false,
            },
          ],
          mentions: [
            {
              id: "reuters:2026/11/26/sector-roundup",
              provider: "reuters",
              url: "https://news.example.com/sector-roundup",
              headline: "Sector Roundup Mention",
              published: "2026-11-26T09:00:00Z",
              snippet: "Mentioned in body text.",
              verified: false,
              has_full_text: true,
            },
          ],
          items: [
            {
              document_id: "doc-1",
              filing_date: "2026-11-25",
              form_type: "current_report",
              title: "Share Buyback Announcement",
              adapter: "earnings_watch",
            },
          ],
        });

        // Renamed Company News heading + count
        assert.ok(html.includes('Company News <span class="badge badge-muted">3</span>'));
        assert.ok(!html.includes("Archived Articles"));

        // Archived verified item has data-open-article, Verified badge, and prefers gist over snippet
        assert.ok(html.includes('data-open-article="ft:2026/11/28/archived-verified"'));
        assert.ok(html.includes('<span class="badge badge-green">Verified</span>'));
        assert.ok(html.includes('<div class="news-article-item-gist">Prominent brief gist summary.</div>'));
        assert.ok(!html.includes("Raw fallback snippet."));

        // Unarchived brief item renders as safe external <a> with Brief badge and NO data-open-article
        assert.ok(
          html.includes('<a class="news-article-item news-article-item-external" href="https://news.example.com/unarchived-brief" target="_blank" rel="noopener noreferrer">')
        );
        assert.ok(html.includes('<span class="badge badge-muted">Brief</span>'));
        assert.ok(!html.includes('data-open-article="null"'));

        // Unsafe URL never rendered as href
        assert.ok(!html.includes("javascript:alert(1)"));
        assert.ok(html.includes('<span class="badge badge-muted">External</span>'));

        // Collapsed Mentioned in drawer
        assert.ok(html.includes('<details class="news-mentions-drawer">'));
        assert.ok(html.includes('<summary>Mentioned in <span class="badge badge-muted">1</span></summary>'));
        assert.ok(html.includes('data-open-article="reuters:2026/11/26/sector-roundup"'));

        // Updated Regulatory & IR Announcements heading
        assert.ok(
          html.includes('Regulatory &amp; IR Announcements (6-K / 8-K / HKEX / ASX / IR) <span class="badge badge-muted">1</span>')
        );

        // When mentions is empty, drawer is omitted
        const noMentionsHtml = app.renderCompanyNewsHtml({
          news_archive_available: true,
          articles: [],
          mentions: [],
          items: [],
        });
        assert.ok(!noMentionsHtml.includes("news-mentions-drawer"));
        """
    )


def test_format_adapter_label_and_nowrap_date_column() -> None:
    _run_node(
        """
        assert.equal(app.formatAdapterLabel("earnings_watch"), "Issuer IR");
        assert.equal(app.formatAdapterLabel("sec_edgar"), "SEC");
        assert.equal(app.formatAdapterLabel("hkexnews"), "HKEX");
        assert.equal(app.formatAdapterLabel("asx"), "ASX");
        assert.equal(app.formatAdapterLabel("esef_xbrl"), "ESEF");
        assert.equal(app.formatAdapterLabel("custom_source"), "custom_source");
        assert.equal(app.formatAdapterLabel(""), "");
        """
    )
    css_path = Path(__file__).resolve().parents[2] / "src/filings_library/web_static/assets/app.css"
    css = css_path.read_text(encoding="utf-8")
    assert ".filing-table td.mono { white-space: nowrap; }" in css


def test_normalize_company_tab_and_zero_doc_default() -> None:
    _run_node(
        """
        assert.equal(app.normalizeCompanyTab("calendar"), "events");
        assert.equal(app.normalizeCompanyTab("CALENDAR"), "events");
        assert.equal(app.normalizeCompanyTab("events"), "events");
        assert.equal(app.normalizeCompanyTab("filings"), "filings");
        assert.equal(app.normalizeCompanyTab("financials"), "financials");
        assert.equal(app.normalizeCompanyTab("news"), "news");
        assert.equal(app.normalizeCompanyTab(""), "filings");
        assert.equal(app.normalizeCompanyTab("unknown"), "filings");

        // Zero-doc company defaults to events tab without dead-end error
        const zeroDocComp = { source_key: "acme", document_count: 0, has_company_facts: false };
        assert.equal(app.defaultCompanyTab(zeroDocComp, ""), "events");
        assert.equal(app.defaultCompanyTab(zeroDocComp, "news"), "news");
        assert.equal(app.defaultCompanyTab(zeroDocComp, "filings"), "filings");
        assert.equal(app.defaultCompanyTab(zeroDocComp, "calendar"), "events");
        assert.equal(app.defaultCompanyTab(zeroDocComp, "financials"), "events");

        // Indexed company defaults to filings
        const indexedComp = { source_key: "nvda", document_count: 12, has_company_facts: true };
        assert.equal(app.defaultCompanyTab(indexedComp, ""), "filings");
        assert.equal(app.defaultCompanyTab(indexedComp, "financials"), "financials");
        assert.equal(app.defaultCompanyTab(indexedComp, "calendar"), "events");

        // Honest coverage counter
        const cov = app.formatCompanyCoverage([zeroDocComp, indexedComp, { source_key: "x", document_count: 3 }]);
        assert.deepEqual(cov, { covered: 2, total: 3, label: "2/3 indexed" });
        """
    )


def test_render_company_events_html_upcoming_past_ir_assets_and_url_safety() -> None:
    _run_node(
        """
        const html = app.renderCompanyEventsHtml({
          calendar: {
            available: true,
            upcoming: [
              {
                id: "ev-1",
                type: "earnings",
                period: "Q4 2026",
                date: "2026-12-10",
                summary: "Q4 2026 Earnings Release",
                when: "After close (16:05 EST)",
                certainty: "ir-confirmed",
                status: "upcoming",
                source_url: "https://ir.example.com/q4-release",
                documents: [
                  { title: "Press Release", role: "release", url: "https://ir.example.com/pr.pdf" },
                  { title: "Bad Doc", role: "bad", url: "javascript:alert(1)" },
                ],
              },
              {
                id: "ev-2",
                type: "investor_day",
                period: "2027",
                date: "2027-01-15",
                release_time: "09:00",
                release_tz: "EST",
                certainty: "estimated",
                status: "upcoming",
                source_url: "http://insecure.example.com/day",
                documents: [],
              },
            ],
            recent_past: [
              {
                id: "ev-0",
                type: "earnings",
                period: "Q3 2026",
                date: "2026-09-10",
                summary: "Q3 2026 Earnings",
                time_hint: "before_open",
                certainty: "ir-confirmed",
                status: "past",
                evidence_url: "https://ir.example.com/q3-evidence",
                documents: [],
              },
            ],
            ir_assets: [
              {
                id: "asset-1",
                category: "presentation",
                title: "Q3 2026 Investor Deck",
                published_date: "2026-09-10",
                url: "https://ir.example.com/q3-deck.pdf",
              },
              {
                id: "asset-2",
                category: "webcast",
                title: "Unsafe Webcast Link",
                published_date: "2026-09-10",
                url: "javascript:void(0)",
              },
            ],
          },
        });

        // Split into Upcoming and Past sections
        assert.ok(html.includes('Upcoming <span class="badge badge-muted">2</span>'));
        assert.ok(html.includes('Past <span class="badge badge-muted">1</span>'));

        // Human-readable timing (never bogus All-day)
        assert.ok(html.includes("After close (16:05 EST)"));
        assert.ok(html.includes("09:00 EST"));
        assert.ok(html.includes("Before open"));
        assert.ok(!html.includes("All-day"));

        // Event summary & fallback
        assert.ok(html.includes("Q4 2026 Earnings Release"));
        assert.ok(html.includes("Investor Day · 2027"));

        // Certainty badges
        assert.ok(html.includes('<span class="badge badge-green">Confirmed</span>'));
        assert.ok(html.includes('<span class="badge badge-muted">Expected</span>'));
        assert.ok(html.includes('<span class="badge badge-muted">Past</span>'));

        // Safe HTTPS links rendered with noopener noreferrer, unsafe URLs rejected
        assert.ok(
          html.includes('<a href="https://ir.example.com/q4-release" target="_blank" rel="noopener noreferrer" class="event-link">Source ↗</a>')
        );
        assert.ok(
          html.includes('<a href="https://ir.example.com/pr.pdf" target="_blank" rel="noopener noreferrer" class="event-doc-link">Press Release ↗</a>')
        );
        assert.ok(
          html.includes('<a href="https://ir.example.com/q3-evidence" target="_blank" rel="noopener noreferrer" class="event-link">Source ↗</a>')
        );
        assert.ok(!html.includes("javascript:"));
        assert.ok(!html.includes("http://insecure.example.com"));

        // Issuer IR Resources section
        assert.ok(html.includes('Issuer IR Resources <span class="badge badge-muted">2</span>'));
        assert.ok(
          html.includes('<a class="ir-asset-card" href="https://ir.example.com/q3-deck.pdf" target="_blank" rel="noopener noreferrer">')
        );
        assert.ok(html.includes("Unsafe Webcast Link"));
        assert.ok(html.includes("ir-asset-card-static"));

        // Empty state
        const emptyHtml = app.renderCompanyEventsHtml({ calendar: { upcoming: [], recent_past: [], ir_assets: [] } });
        assert.ok(emptyHtml.includes("No verified events or IR resources recorded"));
        """
    )


def test_company_header_formats_adapters_next_pill_and_manage_link() -> None:
    _run_node(
        """
        const comp = {
          source_key: "nvda",
          ticker: "NVDA",
          name: "NVIDIA Corp",
          document_count: 14,
          adapters: ["earnings_watch", "sec_edgar", "earnings_watch"],
          latest_filing_date: "2026-11-20",
          next_event: { date: "2027-02-24", summary: "Q4 FY27 Earnings", status: "upcoming" },
        };
        const html = app.renderCompanyHeaderHtml(comp, { embedded: true });
        assert.ok(html.includes("Sources: Issuer IR, SEC"));
        assert.ok(!html.includes("earnings_watch"));
        assert.ok(!html.includes("sec_edgar"));
        assert.ok(html.includes('data-jump-events="1"'));
        assert.ok(html.includes("Next: 2027-02-24 · Q4 FY27 Earnings"));
        assert.ok(html.includes('href="/?view=companies"'));
        assert.ok(html.includes("Manage alerts →"));

        // Standalone mode omits Manage alerts link
        const standaloneHtml = app.renderCompanyHeaderHtml(comp, { embedded: false });
        assert.ok(!standaloneHtml.includes("Manage alerts"));
        """
    )


def test_mobile_master_detail_and_dossier_tabs_css() -> None:
    css_path = Path(__file__).resolve().parents[2] / "src/filings_library/web_static/assets/app.css"
    css = css_path.read_text(encoding="utf-8")
    assert ".matrix-pane > * {\n  flex-shrink: 0;\n}" in css
    dossier_start = css.index(".dossier-tabs {")
    dossier_end = css.index("}", dossier_start)
    dossier_block = css[dossier_start:dossier_end]
    assert "flex: 0 0 auto;" in dossier_block
    assert "overflow-x: auto" not in dossier_block
    assert ".dossier-tab.active {" in css
    mobile_idx = css.index("@media (max-width: 860px)")
    mobile_block = css[mobile_idx:]
    assert "max-height: 30vh" not in mobile_block
    assert ".companies-layout.mobile-show-list .company-list-pane" in mobile_block
    assert ".companies-layout.mobile-show-list .matrix-pane { display: none; }" in mobile_block


def test_company_facts_periodicity_helper() -> None:
    _run_node(
        """
        assert.equal(app.normalizeFactsPeriodicity("quarterly"), "quarterly");
        assert.equal(app.normalizeFactsPeriodicity("QUARTERLY"), "quarterly");
        assert.equal(app.normalizeFactsPeriodicity("annual"), "annual");
        assert.equal(app.normalizeFactsPeriodicity("other"), "annual");
        assert.equal(app.normalizeFactsPeriodicity(null), "annual");

        assert.equal(
          app.companyFactsRequestUrl("nu-holdings", "annual"),
          "/api/companies/nu-holdings/facts?periodicity=annual"
        );
        assert.equal(
          app.companyFactsRequestUrl("nu-holdings", "quarterly"),
          "/api/companies/nu-holdings/facts?periodicity=quarterly"
        );
        """
    )


def test_company_filings_pane_surfaces_load_error_with_retry_instead_of_empty_state() -> None:
    _run_node(
        """
        const comp = { source_key: "bank-of-cyprus", document_count: 27 };

        // Load error must render explicit error + retry button and must NOT show misleading 0-of-27 empty state
        const errHtml = app.renderCompanyFilingsPaneHtml({
          activeComp: comp,
          companyDocs: [],
          familyFilter: "",
          companyDocsError: "HTTP 502",
        });
        assert.ok(errHtml.includes("Failed to load filings: HTTP 502"));
        assert.ok(errHtml.includes('id="retry-company-docs-btn"'));
        assert.ok(!errHtml.includes("All (0)"));
        assert.ok(!errHtml.includes("Showing 0 of 27 filings"));
        assert.ok(!errHtml.includes("No filings stored for this filter yet."));

        // Legitimate empty state (no error) still renders filter pill + empty state
        const emptyHtml = app.renderCompanyFilingsPaneHtml({
          activeComp: { source_key: "new-co", document_count: 0 },
          companyDocs: [],
          familyFilter: "",
          companyDocsError: null,
        });
        assert.ok(emptyHtml.includes("All (0)"));
        assert.ok(emptyHtml.includes("No filings stored for this filter yet."));
        assert.ok(!emptyHtml.includes("retry-company-docs-btn"));

        // Non-empty docs render table + truncation note when document_count > loaded
        const okHtml = app.renderCompanyFilingsPaneHtml({
          activeComp: comp,
          companyDocs: [
            {
              document_id: "doc-1",
              form_family: "results_release",
              display_form_type: "Results Release",
              filing_date: "2026-11-05",
              period_end: "9M 2026",
              title: "Group Financial Results",
              adapter: "earnings_watch",
            },
          ],
          familyFilter: "",
          companyDocsError: null,
        });
        assert.ok(okHtml.includes("Showing 1 of 27 filings"));
        assert.ok(okHtml.includes("Group Financial Results"));
        """
    )


def test_render_as_reported_table_hierarchy_tieout_and_modes() -> None:
    _run_node(
        """
        const payload = {
          statement: "pnl",
          periodicity: "annual",
          unit: "USD",
          scale_label: "$ in millions",
          periods: ["FY2025", "FY2024"],
          period_meta: {
            FY2025: { period_end: "2025-12-31", tie_out: "pass" },
            FY2024: { period_end: "2024-12-31", tie_out: "warn" },
          },
          rows: [
            { concept: "us-gaap:OpExAbstract", label: "Operating Expenses <Test>", depth: 0, is_abstract: true, is_total: false, values: {} },
            {
              concept: "ext:FulfillmentExpense",
              label: "Fulfillment",
              depth: 2,
              is_abstract: false,
              is_total: false,
              is_per_share: false,
              is_shares: false,
              values: {
                FY2025: { val: 100000000000, unit: "USD", document_id: "doc-fy25", end: "2025-12-31", duration: "12M", derived: false, pct_of_rev: 14.3, yoy_pct: 8.5, tie_out: null },
                FY2024: { val: -5000000000, unit: "USD", document_id: "doc-fy24", end: "2024-12-31", duration: "12M", derived: true, pct_of_rev: -0.8, yoy_pct: -2.1, tie_out: null },
              },
            },
            {
              concept: "us-gaap:OperatingIncomeLoss",
              label: "Operating income",
              depth: 0,
              is_abstract: false,
              is_total: true,
              is_per_share: false,
              is_shares: false,
              values: {
                FY2025: { val: 80000000000, unit: "USD", document_id: "doc-fy25", end: "2025-12-31", duration: "12M", derived: false, pct_of_rev: 11.4, yoy_pct: 17.6, tie_out: "pass" },
              },
            },
          ],
          checks: [{ period: "FY2024", parent_label: "Operating income", status: "warn", diff: 5000000 }],
        };

        const valHtml = app.renderAsReportedTableHtml(payload, { metricMode: "values" });
        assert.ok(valHtml.includes('class="fin-row-abstract"'));
        assert.ok(valHtml.includes("Operating Expenses &lt;Test&gt;"));
        assert.ok(valHtml.includes('padding-left:38px')); // 10 + 2*14
        assert.ok(valHtml.includes('class="fin-row-total"'));
        assert.ok(valHtml.includes('class="fin-tieout-pass"'));
        assert.ok(valHtml.includes('class="fin-tieout-warn"'));
        assert.ok(valHtml.includes('data-jump-doc="doc-fy25"'));
        assert.ok(valHtml.includes(">100,000</button>"));
        assert.ok(valHtml.includes(">(5,000) ~</button>"));

        const inlineYoyHtml = app.renderAsReportedTableHtml(payload, { metricMode: "values", inlineYoy: true });
        assert.ok(inlineYoyHtml.includes('class="fin-inline-yoy pos">+8.5%</span>'));

        const ascHtml = app.renderAsReportedTableHtml(payload, { metricMode: "values", order: "asc" });
        assert.ok(ascHtml.indexOf("FY2024") < ascHtml.indexOf("FY2025"));

        const pctHtml = app.renderAsReportedTableHtml(payload, { metricMode: "pct_rev" });
        assert.ok(pctHtml.includes(">14.3%</button>"));

        const yoyHtml = app.renderAsReportedTableHtml(payload, { metricMode: "yoy" });
        assert.ok(yoyHtml.includes(">+8.5%</button>"));
        assert.ok(yoyHtml.includes("fin-num-pos"));
        assert.ok(yoyHtml.includes(">-2.1%</button>"));
        assert.ok(yoyHtml.includes("fin-num-neg"));
        """
    )


def test_render_valuation_chips_chart_and_ratios_pane() -> None:
    _run_node(
        """
        // Null valuation renders nothing; bank renders P/TBV, P/BV, TBV, Total Yield
        assert.equal(app.renderValuationChipsHtml(null), "");
        const bankVal = {
          template: "bank",
          currency: "GBP",
          market_cap: 55.2e9,
          total_equity: 78.24e9,
          nci: 0.45e9,
          at1_equity: 12.72e9,
          book_value: 65.06e9,
          intangibles: 8.28e9,
          tangible_book_value: 56.78e9,
          p_to_bv: 0.85,
          p_to_tbv: 0.97,
          rotbv_pct: 11.4,
          dividend_yield_pct: 2.85,
          dividend_yield_source: "filings",
          buyback_yield_pct: 1.81,
          buyback_label: "Active auth.",
          total_shareholder_yield_pct: 4.66,
          bs_period: "FY2025",
        };
        const bankChips = app.renderValuationChipsHtml(bankVal);
        assert.ok(bankChips.includes("<em>P/TBV</em>"));
        assert.ok(bankChips.includes("0.97x"));
        assert.ok(bankChips.includes("<em>P/BV</em>"));
        assert.ok(bankChips.includes("<em>Total Yield</em>"));
        assert.ok(!bankChips.includes("<em>EV</em>"));

        // Buyback-only bank (no cash dividend) must label "Buyback Yield", never "Total Yield"
        const bbOnlyChips = app.renderValuationChipsHtml({
          template: "bank",
          currency: "USD",
          buyback_yield_pct: 1.81,
          dividend_yield_pct: null,
          total_shareholder_yield_pct: 1.81,
        });
        assert.ok(bbOnlyChips.includes("<em>Buyback Yield</em>"));
        assert.ok(!bbOnlyChips.includes("<em>Total Yield</em>"));

        // Dividend-only bank labels "Div Yield"
        const divOnlyChips = app.renderValuationChipsHtml({
          template: "bank",
          currency: "EUR",
          dividend_yield_pct: 4.01,
          buyback_yield_pct: null,
          total_shareholder_yield_pct: 4.01,
        });
        assert.ok(divOnlyChips.includes("<em>Div Yield</em>"));
        assert.ok(!divOnlyChips.includes("<em>Total Yield</em>"));

        const bankPane = app.renderRatiosValuationPaneHtml(
          { template: "bank", ratios_periods: ["FY2025"], ratios: [] },
          bankVal
        );
        assert.ok(bankPane.includes("Bank Valuation &amp; Equity → TBV → CET1 Bridge"));
        assert.ok(bankPane.includes("Tangible Book Value (TBV)"));
        assert.ok(bankPane.includes("4.66%"));

        const val = {
          template: "corporate",
          currency: "USD",
          market_currency: "USD",
          market_cap: 3500e9,
          enterprise_value: 3400e9,
          total_debt: 48e9,
          cash_and_st_investments: 148e9,
          net_debt: -100e9,
          minority_interest: 0,
          preferred_stock: 0,
          operating_lease_liabilities: 15e9,
          ebitda: 150e9,
          revenue: 420e9,
          free_cash_flow: 75e9,
          ev_to_ebitda: 22.7,
          ev_to_revenue: 8.1,
          ev_to_fcf: 45.3,
          net_debt_to_ebitda: -0.67,
          bs_period: "2026-Q3",
          flow_period: "LTM (2026-Q3)",
          flow_is_ltm: true,
          fx_rate: 1.0,
        };
        const chips = app.renderValuationChipsHtml(val);
        assert.ok(chips.includes("<em>EV</em>"));
        assert.ok(chips.includes("$3.40T"));
        assert.ok(chips.includes("<em>Net Cash</em>"));
        assert.ok(chips.includes("$100.0B"));
        assert.ok(chips.includes("<em>LTM EBITDA</em>"));
        assert.ok(chips.includes("22.7x"));

        const facts = {
          template: "corporate",
          ratios_periods: ["LTM", "FY2025", "FY2024"],
          ltm_meta: { as_of_period: "2026-Q3" },
          ratios: [
            {
              key: "ebitda",
              label: "EBITDA",
              section: "Profitability",
              format: "currency",
              unit: "USD",
              formula: "Operating Income + D&A",
              values: { LTM: { val: 150e9, unit: "USD" }, FY2025: { val: 140e9, unit: "USD" }, FY2024: { val: 120e9, unit: "USD" } },
            },
          ],
        };
        const pane = app.renderRatiosValuationPaneHtml(facts, val, { order: "desc", chartKeys: ["ebitda"] });
        assert.ok(pane.includes("Corporate Valuation &amp; Leverage Bridge"));
        assert.ok(pane.includes("fin-chart-svg"));
        assert.ok(pane.includes("EBITDA"));
        assert.ok(pane.includes("2026-Q3"));
        """
    )


def test_render_as_reported_error_banner_html() -> None:
    _run_node(
        """
        assert.equal(app.renderAsReportedErrorBannerHtml(null), "");
        assert.equal(app.renderAsReportedErrorBannerHtml(""), "");
        const html = app.renderAsReportedErrorBannerHtml("HTTP 404 <bad>");
        assert.ok(html.includes('role="alert"'));
        assert.ok(html.includes("HTTP 404 &lt;bad&gt;"));
        assert.ok(html.includes('id="retry-as-reported-btn"'));
        """
    )


def test_render_company_filings_pane_loading_state() -> None:
    _run_node(
        """
        const loadingHtml = app.renderCompanyFilingsPaneHtml({
          activeComp: { source_key: "amazon", document_count: 10 },
          companyDocs: [],
          companyDocsLoading: true,
        });
        assert.ok(loadingHtml.includes("Loading filings…"));
        assert.ok(!loadingHtml.includes("No filings stored"));
        """
    )


def test_sync_company_rail_active_state_updates_classes_in_place() -> None:
    _run_node(
        """
        const makeRow = (attrs, initiallyActive = false) => {
          const classes = new Set(initiallyActive ? ["company-row", "active"] : ["company-row"]);
          return {
            dataset: { ...attrs },
            classList: {
              toggle(cls, on) {
                if (on) classes.add(cls);
                else classes.delete(cls);
              },
              contains(cls) {
                return classes.has(cls);
              },
            },
          };
        };
        const latestRow = makeRow({}, false);
        const googRow = makeRow({ selectCompany: "alphabet" }, true);
        const amznRow = makeRow({ selectCompany: "amazon" }, false);
        const listEl = {
          querySelectorAll(sel) {
            if (sel === "[data-select-latest]") return [latestRow];
            if (sel === "[data-select-company]") return [googRow, amznRow];
            return [];
          },
        };

        app.syncCompanyRailActiveState(listEl, "amazon", null);
        assert.equal(latestRow.classList.contains("active"), false);
        assert.equal(googRow.classList.contains("active"), false);
        assert.equal(amznRow.classList.contains("active"), true);

        app.syncCompanyRailActiveState(listEl, null, null);
        assert.equal(latestRow.classList.contains("active"), true);
        assert.equal(amznRow.classList.contains("active"), false);

        app.syncCompanyRailActiveState(listEl, null, "unknown-co");
        assert.equal(latestRow.classList.contains("active"), false);
        """
    )


def test_api_get_forwards_abort_signal() -> None:
    _run_node(
        """
        let seenOpts = null;
        const ac = new AbortController();
        globalThis.fetch = async (_url, opts) => {
          seenOpts = opts;
          return { status: 200, ok: true, json: async () => ({ ok: true }) };
        };
        const res = await app.apiGet("/api/test", { signal: ac.signal });
        assert.deepEqual(res, { ok: true });
        assert.equal(seenOpts.credentials, "same-origin");
        assert.equal(seenOpts.signal, ac.signal);
        """
    )


def test_create_response_cache_ttl_and_lru_eviction() -> None:
    _run_node(
        """
        let now = 1000;
        const cache = app.createResponseCache({ ttlMs: 500, maxEntries: 2, nowFn: () => now });
        cache.set("a", { v: 1 });
        cache.set("b", { v: 2 });
        assert.deepEqual(cache.get("a"), { v: 1 }); // refreshes "a" as most recently used
        cache.set("c", { v: 3 }); // evicts "b"
        assert.equal(cache.get("b"), undefined);
        assert.deepEqual(cache.get("a"), { v: 1 });
        assert.deepEqual(cache.get("c"), { v: 3 });

        now += 501;
        assert.equal(cache.get("a"), undefined);
        assert.equal(cache.get("c"), undefined);
        """
    )


def test_select_company_lazy_loads_active_tab_and_preserves_sidebar_dom() -> None:
    src = APP_JS.read_text(encoding="utf-8")
    css = (
        Path(__file__).resolve().parents[2] / "src/filings_library/web_static/assets/app.css"
    ).read_text(encoding="utf-8")

    # .company-row prevents micro-drag text selection from swallowing clicks
    row_idx = css.index(".company-row {")
    row_block = css[row_idx : css.index("}", row_idx)]
    assert "user-select: none;" in row_block

    # selectCompany short-circuits re-clicking the already-selected company, cancels in-flight
    # fetches, and only loads the active tab (no eager 5-endpoint fanout).
    sel_start = src.index("async function selectCompany(")
    sel_end = src.index("function renderCompanyListItems(", sel_start)
    sel_body = src[sel_start:sel_end]
    assert "state.selectedCompany === sourceKey" in sel_body
    assert "nextCompanySignal()" in sel_body
    assert "loadCompanyDocs(" in sel_body
    assert "loadCompanyFinancialsForTab(" in sel_body
    assert "loadCompanyEventsTab(" in sel_body
    assert "loadCompanyNews(" in sel_body
    assert "/api/documents?" not in sel_body
    assert "/calendar" not in sel_body
    assert "/capital-returns" not in sel_body

    # renderCompaniesView preserves .company-list-pane and .matrix-pane.scrollTop
    rv_start = src.index("function renderCompaniesView(")
    rv_body = src[rv_start : rv_start + 6200]
    assert 'main.querySelector(".companies-layout")' in rv_body
    assert "syncCompanyRailActiveState(" in rv_body
    assert "matrixPane.innerHTML = matrixHtml;" in rv_body
    assert "matrixPane.scrollTop = prevScrollTop;" in rv_body


def test_sort_financial_periods_canonical_across_combined_annual_quarterly() -> None:
    _run_node(
        """
        // Combined (FY+Q) arrives ascending from backend; must honor both asc and desc canonically.
        const combined = ["FY2023", "FY2024", "FY2025", "2026-Q1", "2026-Q2", "2026-Q3", "LTM"];
        assert.deepEqual(
          app.sortFinancialPeriods(combined, {}, "asc"),
          ["FY2023", "FY2024", "FY2025", "2026-Q1", "2026-Q2", "2026-Q3", "LTM"]
        );
        assert.deepEqual(
          app.sortFinancialPeriods(combined, {}, "desc"),
          ["LTM", "2026-Q3", "2026-Q2", "2026-Q1", "FY2025", "FY2024", "FY2023"]
        );

        // Annual arrives descending from backend; must also honor both asc and desc canonically.
        const annual = ["LTM", "FY2025", "FY2024", "FY2023"];
        assert.deepEqual(
          app.sortFinancialPeriods(annual, {}, "asc"),
          ["FY2023", "FY2024", "FY2025", "LTM"]
        );
        assert.deepEqual(
          app.sortFinancialPeriods(annual, {}, "desc"),
          ["LTM", "FY2025", "FY2024", "FY2023"]
        );
        """
    )


def test_market_strip_uses_theme_contrast_tokens_not_hardcoded_dark_reds() -> None:
    css = (
        Path(__file__).resolve().parents[2] / "src/filings_library/web_static/assets/app.css"
    ).read_text(encoding="utf-8")
    assert ".mkt-delta.pos { color: var(--ok); font-weight: 600; }" in css
    assert ".mkt-delta.neg { color: var(--bad); font-weight: 600; }" in css
    assert "color: #15803d;" not in css
    assert "color: #b91c1c;" not in css
    assert ".mkt-range-track {" in css and "height: 6px;" in css


def test_financials_tab_gating_and_rail_badges_for_non_xbrl_issuers() -> None:
    _run_node(
        """
        const pdfComp = {
          source_key: "beta",
          document_count: 5,
          has_company_facts: false,
          has_as_reported: true,
          financials_source: "pdf",
          period_scheme: "half-year",
        };
        const xbrlComp = {
          source_key: "alpha",
          document_count: 10,
          has_company_facts: true,
          has_as_reported: true,
          financials_source: "xbrl",
          period_scheme: "calendar-q",
        };
        const legacyXbrlComp = {
          source_key: "legacy",
          document_count: 4,
          has_company_facts: true,
        };
        const noFinComp = {
          source_key: "empty",
          document_count: 3,
          has_company_facts: false,
          has_as_reported: false,
          financials_source: null,
        };

        assert.equal(app.hasCompanyFinancials(pdfComp), true);
        assert.equal(app.hasCompanyFinancials(xbrlComp), true);
        assert.equal(app.hasCompanyFinancials(noFinComp), false);

        // defaultCompanyTab allows "financials" when has_as_reported=true & has_company_facts=false
        assert.equal(app.defaultCompanyTab(pdfComp, "financials"), "financials");
        assert.equal(app.defaultCompanyTab(noFinComp, "financials"), "filings");

        // Rail badges: FIN for pdf, XBRL for xbrl and legacy has_company_facts
        const pdfBadge = app.renderCompanyFinancialsBadgeHtml(pdfComp);
        assert.equal(pdfBadge, '<span class="badge badge-muted">FIN</span>');
        assert.ok(!pdfBadge.includes("XBRL"));

        assert.equal(
          app.renderCompanyFinancialsBadgeHtml(xbrlComp),
          '<span class="badge badge-green">XBRL</span>'
        );
        assert.equal(
          app.renderCompanyFinancialsBadgeHtml(legacyXbrlComp),
          '<span class="badge badge-green">XBRL</span>'
        );
        assert.equal(app.renderCompanyFinancialsBadgeHtml(noFinComp), "");
        """
    )


def test_half_year_interim_label_and_empty_periodicity_preserves_toolbar() -> None:
    _run_node(
        """
        const halfYearComp = {
          source_key: "hkex-co",
          has_company_facts: false,
          has_as_reported: true,
          financials_source: "pdf",
          period_scheme: "half-year",
        };
        const quarterlyComp = {
          source_key: "us-co",
          has_company_facts: true,
          has_as_reported: true,
          financials_source: "xbrl",
          period_scheme: "calendar-q",
        };
        const sampleAr = {
          has_as_reported: true,
          available_statements: ["pnl", "bs", "cf"],
          statement: "cf",
          title: "Cash Flows",
          periodicity: "quarterly",
          unit: "HKD",
          periods: ["2026-H1"],
          period_meta: { "2026-H1": { period_end: "2026-06-30" } },
          rows: [],
          checks: [],
        };

        // Half-year issuer renders "Interim" instead of "Quarterly", hides "Standalone Q", and omits XBRL-only subtabs
        const hyCfHtml = app.renderCompanyFinancialsPaneHtml({
          activeComp: halfYearComp,
          selectedCompany: "hkex-co",
          subtab: "cf",
          ar: sampleAr,
          arPeriodicity: "quarterly",
          arCfMode: "ytd",
        });
        assert.ok(hyCfHtml.includes('data-ar-periodicity="quarterly">Interim</button>'));
        assert.ok(!hyCfHtml.includes('data-ar-periodicity="quarterly">Quarterly</button>'));
        assert.ok(!hyCfHtml.includes("Standalone Q"));
        assert.ok(!hyCfHtml.includes('data-fin-subtab="ratios"'));
        assert.ok(!hyCfHtml.includes('data-fin-subtab="standardized"'));

        // Quarterly issuer still renders "Quarterly" and "Standalone Q" on CF
        const qCfHtml = app.renderCompanyFinancialsPaneHtml({
          activeComp: quarterlyComp,
          selectedCompany: "us-co",
          subtab: "cf",
          ar: sampleAr,
          arPeriodicity: "quarterly",
          arCfMode: "ytd",
        });
        assert.ok(qCfHtml.includes('data-ar-periodicity="quarterly">Quarterly</button>'));
        assert.ok(qCfHtml.includes("Standalone Q"));
        assert.ok(qCfHtml.includes('data-fin-subtab="ratios"'));
        assert.ok(qCfHtml.includes('data-fin-subtab="standardized"'));

        // Empty periodicity with available_statements keeps the periodicity toolbar visible instead of falling through to Standardized
        const emptyPeriodHtml = app.renderCompanyFinancialsPaneHtml({
          activeComp: halfYearComp,
          selectedCompany: "hkex-co",
          subtab: "pnl",
          ar: { has_as_reported: false, available_statements: ["pnl", "bs"] },
          arPeriodicity: "quarterly",
        });
        assert.ok(emptyPeriodHtml.includes('data-ar-periodicity="annual">Annual</button>'));
        assert.ok(emptyPeriodHtml.includes('data-ar-periodicity="quarterly">Interim</button>'));
        assert.ok(emptyPeriodHtml.includes("No as-reported interim data for this statement yet."));
        assert.ok(!emptyPeriodHtml.includes("No standardized"));

        // Even for an XBRL issuer with available_statements, empty periodicity must NOT fall through to Standardized
        const xbrlEmptyPeriodHtml = app.renderCompanyFinancialsPaneHtml({
          activeComp: quarterlyComp,
          selectedCompany: "us-co",
          subtab: "pnl",
          ar: { has_as_reported: false, available_statements: ["pnl"] },
          arPeriodicity: "quarterly",
          facts: { has_facts: true, periodicity: "annual", rows: [], periods: [] },
        });
        assert.ok(xbrlEmptyPeriodHtml.includes('data-ar-periodicity="annual">Annual</button>'));
        assert.ok(xbrlEmptyPeriodHtml.includes('data-ar-periodicity="quarterly">Quarterly</button>'));
        assert.ok(xbrlEmptyPeriodHtml.includes("No as-reported quarterly data for this statement yet."));
        assert.ok(!xbrlEmptyPeriodHtml.includes("No standardized"));
        """
    )


def test_quarterly_time_series_grouped_headers_range_slicer_export_and_chart_thinning() -> None:
    _run_node(
        """
        const periods15 = [
          "2023-Q1", "2023-Q2", "2023-Q3", "2023-Q4",
          "2024-Q1", "2024-Q2", "2024-Q3", "2024-Q4",
          "2025-Q1", "2025-Q2", "2025-Q3", "2025-Q4",
          "2026-Q1", "2026-Q2", "2026-Q3",
        ];
        // Slicing: 2y -> 8 newest, 4y -> up to 16 newest, all -> all
        const asc2y = app.sliceFinancialPeriods(periods15, {}, { order: "asc", range: "2y", isQuarterly: true });
        assert.equal(asc2y.length, 8);
        assert.equal(asc2y[0], "2024-Q4");
        assert.equal(asc2y[7], "2026-Q3");

        const desc2y = app.sliceFinancialPeriods(periods15, {}, { order: "desc", range: "2y", isQuarterly: true });
        assert.equal(desc2y.length, 8);
        assert.equal(desc2y[0], "2026-Q3");
        assert.equal(desc2y[7], "2024-Q4");

        const asc4y = app.sliceFinancialPeriods(periods15, {}, { order: "asc", range: "4y", isQuarterly: true });
        assert.equal(asc4y.length, 15);

        // Two-tier year-grouped header + FY boundaries + latest column + YTD tag
        const periodMeta = Object.fromEntries(periods15.map((p) => [p, { period_end: `${p.slice(0, 4)}-09-30` }]));
        const { theadHtml, colClasses } = app.buildFinancialTableThead(periods15, periodMeta, {
          labelTitle: "Line Item",
          order: "asc",
        });
        assert.ok(theadHtml.includes('class="fin-year-group-row" data-export-skip="1"'));
        assert.ok(theadHtml.includes('colspan="4"'));
        assert.ok(theadHtml.includes("2026 <span class=\\"fin-ytd-tag\\">YTD</span>"));
        assert.ok(theadHtml.includes('data-export-label="2026-Q3"'));
        assert.ok(colClasses[4].includes("fin-fy-start")); // 2024-Q1
        assert.ok(colClasses[14].includes("fin-col-latest")); // 2026-Q3

        // Export-safe tableToDelimited skips year-group row and uses canonical data-export-label
        const fakeTable = {
          querySelector(sel) {
            if (sel === "tr[data-export-skip='1'] th[rowspan]") return { textContent: "Line Item" };
            return null;
          },
          querySelectorAll(sel) {
            if (sel !== "tr") return [];
            return [
              { dataset: { exportSkip: "1" }, classList: { contains: () => false }, querySelectorAll: () => [] },
              {
                dataset: {},
                classList: { contains: (c) => c === "fin-subperiod-row" },
                querySelectorAll: () => [
                  { dataset: { exportLabel: "2025-Q4" }, textContent: "Q4" },
                  { dataset: { exportLabel: "2026-Q1" }, textContent: "Q1" },
                ],
              },
              {
                dataset: {},
                classList: { contains: () => false },
                querySelectorAll: () => [
                  { dataset: {}, textContent: "Total assets" },
                  { dataset: {}, textContent: "72,297" },
                  { dataset: {}, textContent: "71,675" },
                ],
              },
            ];
          },
        };
        const csv = app.tableToDelimited(fakeTable, ",");
        assert.equal(csv, 'Line Item,2025-Q4,2026-Q1\\nTotal assets,"72,297","71,675"');

        // Chart x-axis label thinning for 15Q series (<= 9 x-labels, includes first and last)
        const vals = Object.fromEntries(periods15.map((p, i) => [p, { val: (50 + i) * 1e9, unit: "EUR" }]));
        const chartSvg = app.renderFinancialsChartSvg(
          [{ key: "assets", label: "Total assets", values: vals, unit: "EUR" }],
          periods15,
          ["assets"]
        );
        const xTexts = [...chartSvg.matchAll(/<text[^>]+y="162"[^>]*>([^<]+)<\\/text>/g)].map((m) => m[1]);
        assert.ok(xTexts.length >= 4 && xTexts.length <= 9, `expected thinned labels, got ${xTexts.length}`);
        assert.equal(xTexts[0], "2023-Q1");
        assert.equal(xTexts[xTexts.length - 1], "2026-Q3");

        // Pane renders range select, dense table, auto-scroll-right, and empty-quarterly CTA
        const ar15 = {
          has_as_reported: true,
          available_statements: ["bs"],
          periodicity: "quarterly",
          title: "Consolidated Balance Sheet",
          scale_label: "€ in millions",
          periods: periods15,
          period_meta: periodMeta,
          rows: [{ concept: "databook:bs:assets", label: "Total assets", depth: 1, is_abstract: false, is_total: true, values: vals }],
          checks: [],
        };
        const paneHtml = app.renderCompanyFinancialsPaneHtml({
          activeComp: { source_key: "synth-bank", has_as_reported: true, has_company_facts: true, period_scheme: "calendar-q" },
          selectedCompany: "synth-bank",
          subtab: "bs",
          ar: ar15,
          arPeriodicity: "quarterly",
          order: "asc",
          range: "4y",
        });
        assert.ok(paneHtml.includes('id="fin-range-select"'));
        assert.ok(paneHtml.includes("fin-table-dense"));
        assert.ok(paneHtml.includes('data-fin-autoscroll="right"'));
        assert.ok(paneHtml.includes("max_periods=20"));

        const emptyQArHtml = app.renderCompanyFinancialsPaneHtml({
          activeComp: { source_key: "synth-bank", has_as_reported: true, has_company_facts: true, period_scheme: "calendar-q" },
          selectedCompany: "synth-bank",
          subtab: "pnl",
          ar: { has_as_reported: true, available_statements: ["pnl", "bs"], periodicity: "quarterly", periods: [], rows: [], period_meta: {}, checks: [] },
          arPeriodicity: "quarterly",
        });
        assert.ok(emptyQArHtml.includes('data-jump-standardized-q="1"'));
        assert.ok(emptyQArHtml.includes("View Standardized (Quarterly)"));
        """
    )


def test_slice_a_pdf_page_url_pre_highlight_reconciliation_and_proof_dock() -> None:
    _run_node(
        """
        // 1. PDF raw URL appends #page=N only for valid page:N locators
        assert.equal(app.buildPdfRawUrl("doc-1", "page:117"), "/api/documents/doc-1/raw#page=117");
        assert.equal(app.buildPdfRawUrl("doc-1", "page:1"), "/api/documents/doc-1/raw#page=1");
        assert.equal(app.buildPdfRawUrl("doc-1", "item:8#p2"), "/api/documents/doc-1/raw");
        assert.equal(app.buildPdfRawUrl("doc-1", ""), "/api/documents/doc-1/raw");

        // 2. pdftotext -layout page renders inside <pre class="pdf-layout-pre"> (never collapsed to <p>)
        //    and highlights the exact printed token on the matching row without comma-splitting
        const pdfPageMd = [
          "<!-- page: 117 -->",
          "Consolidated Statement of Profit or Loss",
          "                                              2025         2024",
          "Revenue                              5    45,456,166   39,241,431",
          "Cost of sales                            (24,077,056) (23,225,309)",
          "Gross profit                              21,379,110   16,016,122",
        ].join("\\n");
        const renderedPdf = app.renderMarkdown(pdfPageMd, "", "Page 117", {
          isPdfLayout: true,
          highlightTarget: {
            label: "Cost of sales",
            printedValue: "(24,077,056)",
            val: -24077056000,
            sourceScale: 1000,
          },
        });
        assert.ok(renderedPdf.includes('<pre class="pdf-layout-pre">'), "PDF layout must render in <pre>");
        assert.ok(!renderedPdf.includes("<p>Consolidated Statement"), "PDF layout must not collapse into <p>");
        assert.ok(
          renderedPdf.includes('<span class="pdf-line pdf-line-hit">') &&
            renderedPdf.includes('<mark class="proof-hit">(24,077,056)</mark>'),
          "exact printed value on matching row must be highlighted"
        );
        // Must not comma-split into separate 24 / 077 / 056 marks
        assert.ok(!renderedPdf.includes('<mark class="proof-hit">24</mark>'));

        // 3. Pipe table row + cell highlighting works for Databook / HTML tables
        const pipeMd = [
          "| Line Item | FY2025 | FY2024 |",
          "| --- | --- | --- |",
          "| Revenue | 14,820 | 12,345 |",
          "| Cost of sales | (9,100) | (7,800) |",
        ].join("\\n");
        const renderedTable = app.renderMarkdown(pipeMd, "", "Income Statement", {
          highlightTarget: {
            label: "Cost of sales",
            printedValue: "(9,100)",
            val: -9100000000,
            sourceScale: 1000000,
          },
        });
        assert.ok(renderedTable.includes('class="proof-row-hit"'));
        assert.ok(renderedTable.includes('class="proof-cell-hit"'));
        assert.ok(renderedTable.includes('<mark class="proof-hit">(9,100)</mark>'));

        // 4. Reconciliation & comparative helpers
        const rec = app.buildProofReconciliation({
          printedValue: "(24,077,056)",
          sourceScale: 1000,
          unit: "RMB",
          displayedText: "-24,077.1M",
        });
        assert.ok(rec.includes("(24,077,056)"));
        assert.ok(rec.includes("RMB'000") || rec.includes("thousands"));
        assert.ok(rec.includes("-24,077.1M"));

        assert.equal(
          app.isComparativeSource({ filingPeriodEnd: "2026-09-30", periodEnd: "2025-12-31" }),
          true
        );
        assert.equal(
          app.isComparativeSource({ filingPeriodEnd: "2025-12-31", periodEnd: "2025-12-31" }),
          false
        );

        // 5. Proof URL serialization round-trip
        const encoded = app.serializeProofParam({
          documentId: "doc-123",
          locator: "page:117",
          rowKey: "pdf:pnl:cost_of_revenue",
          period: "FY2025",
        });
        assert.deepEqual(app.parseProofParam(encoded), {
          documentId: "doc-123",
          locator: "page:117",
          rowKey: "pdf:pnl:cost_of_revenue",
          period: "FY2025",
        });

        // 6. Proof dock HTML renders reconciliation strip, provenance chip, comparative badge, and operand chips
        const dockHtml = app.renderSourceProofDockHtml({
          open: true,
          heightPx: 320,
          viewMode: "extracted",
          loading: false,
          error: null,
          target: {
            documentId: "doc-ar-2025",
            locator: "page:117",
            label: "Cost of sales",
            period: "FY2024",
            displayedText: "-23,225.3M",
            printedValue: "(23,225,309)",
            sourceScale: 1000,
            unit: "RMB",
            formType: "Annual Report",
            filingDate: "2026-04-01",
            filingPeriodEnd: "2025-12-31",
            periodEnd: "2024-12-31",
            derived: true,
            components: [
              { label: "Q2 6M", val: 240e6, unit: "USD", document_id: "doc-q2", locator: "page:18", printed_value: "240", operator: "+" },
              { label: "Q1 3M", val: 110e6, unit: "USD", document_id: "doc-q1", locator: "page:14", printed_value: "110", operator: "-" },
            ],
          },
          docDetail: {
            document: {
              document_id: "doc-ar-2025",
              source_mime: "application/pdf",
              has_raw_artifact: true,
              display_form_type: "Annual Report",
              filing_date: "2026-04-01",
              source_url: "https://example.com/ar2025.pdf",
            },
          },
          sectionData: {
            locator: "page:117",
            title: "Page 117",
            markdown: pdfPageMd,
            citation: "[2359 Annual Report 2025 · page:117]",
          },
        });
        assert.ok(dockHtml.includes("proof-dock"));
        assert.ok(dockHtml.includes("Comparative column in later filing"));
        assert.ok(dockHtml.includes("/api/documents/doc-ar-2025/raw#page=117"));
        assert.ok(dockHtml.includes("data-proof-operand"));
        assert.ok(dockHtml.includes('<pre class="pdf-layout-pre">'));
        """
    )


def test_market_price_chart_mixed_basis_and_controls() -> None:
    _run_node(
        """
        const flat = {status: "ok", price_basis: "split_adjusted", summary: {currency: "GBP"},
          series: [{date:"2026-06-01", close:50}, {date:"2026-06-02", close:50}], markers:[]};
        assert.ok(app.renderMarketChartSvg(flat).includes('aria-label="Split-adjusted EOD price chart"'));
        const raw = app.renderMarketChartSvg({...flat, price_basis: "unadjusted"});
        assert.ok(raw.includes('aria-label="Unadjusted EOD price chart"'));
        const unavailable = {...flat, status: "adjusted_unavailable", price_basis: "unavailable"};
        for (const render of [app.renderMarketChartSvg, app.renderMarketHeaderStrip]) {
          for (const data of [unavailable, {summary: {status: "adjusted_unavailable", close: null}},
              {summary: {price_basis: "unavailable"}}, {...flat, price_basis: "unavailable"}]) {
            const html = render(data);
            assert.ok(html.includes('role="status"') && html.includes("unavailable"));
            assert.ok(!html.includes("<svg"));
          }
        }
        assert.equal(app.renderMarketHeaderStrip({status: "unmapped"}), "");
        """
    )
