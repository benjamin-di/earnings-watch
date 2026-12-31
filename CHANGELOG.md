# Changelog

## [0.61.0] - 2026-12-31

### Changed

- Require an initialized filings database (`filings-library init` or `filings-library sync`) before running read-only filings CLI commands or `filings-library serve`, and refuse to open writable filings stores whose `PRAGMA user_version` exceeds the supported schema version.
- Restrict HLS webcast transcription to bounded local VOD staging (single-file byterange and bounded multi-segment playlists with `#EXT-X-ENDLIST`, rejecting `#EXT-X-MAP`, cross-host URIs, and remote `ffmpeg` network access) and restrict local audio normalization to `-protocol_whitelist file`.
- Wrap the `earnings_market_data` MCP tool in the standard `@envelope` response format and reject duplicate `Authorization` headers in bearer authentication.
- Stream ESEF HTTP, remote ZIP range/central-directory/decompression, SEC segment, and TLS AIA certificate fetches under explicit byte caps and strict `206 Content-Range` validation.

### Added

- Add `filings-library init` to initialize the filings SQLite database and content-addressed store explicitly and idempotently.
- Report scope-split degraded bank coverage (`incomplete_followed`, `incomplete_peers`, `incomplete_keys`) in `/api/banks/comps`, include a `COVERAGE` check row in `/api/banks/comps/export/xlsx`, and display a scope-aware incomplete-coverage warning banner in the Bank Peer Comps UI.

### Fixed

- Defer filings routine-report eviction into the transactional document admission path so quota failures roll back atomically without deleting victims or leaving orphan CAS blobs, exempt zero-delta link-to-full upgrades from eviction, protect amendment base documents from eviction, and prevent concurrent duplicate `external_id` writes from downgrading full filings.
- Publish SEC `companyfacts` and per-issuer `backfill-capital-returns --rebuild` updates atomically, and reject writes on read-only CAS handles.
- Preserve the last good bank snapshot when a refresh fails, record refresh failures against the input data version so missing CAS objects surface as incomplete until recovered, and keep followed-only Bank Peer Comps scope filtering, medians, export links, and warnings consistent when all followed banks fail.
- Commit market session bars, corporate actions, replace windows, and upcoming dividends in a single `eod-market-data` batch per issuer.
- Stage `earnings.db` initialization and `calendar.key` creation privately before exclusive `os.link` publication, reject empty keys or unsupported schema versions before mutating journal mode, and stage `restore()` (WAL switch, `database_id` rotation and read-back verification, and integrity checks) before backing up into the destination database with a progress-aware lock deadline.
- Classify transient DNS (`EAI_AGAIN`/`EAI_FAIL`) and HTTP 429/5xx/timeout errors during webcast transcription as retryable without exhausting retries in a single drain, and scrub signed media URLs from persisted job errors and CLI diagnostics.

### Upgrade

- Action required: none for existing installations; fresh deployments must run `filings-library init` (or `filings-library sync`) before read-only filings commands or `filings-library serve`.
- Rollback: Compatible with 0.60.3 storage and configuration.

## [0.60.3] - 2026-12-30

### Changed

- Showcase the filings and financials web workspace in `README.md` and `docs/FINANCIALS.md` with public SEC Alphabet and NVIDIA screenshots, relax stale `<0.59` example dependency pins, and remove stale `:0.1.0` tags from `compose.yaml`.

### Fixed

- Require exact standalone flow durations (`3M` for quarters, `6M` for half-years, `12M` for full years) when building P&L and cash flow statement cells so cumulative year-to-date observations cannot leak into quarterly columns.
- Reject inverted or oversized `period_end` spans when deriving standalone quarters from year-to-date observations.
- Upgrade `period_scheme` from `calendar-q` to `fiscal-q` when SEC identity enrichment resolves a non-December fiscal year end.

### Upgrade

- Action required: none.
- Rollback: Compatible with 0.60.2 storage and configuration.

## [0.60.2] - 2026-12-29

### Changed

- Update the worker image's bundled agent CLIs to `@anthropic-ai/claude-code@2.1.358` and `@openai/codex@0.180.0`.

### Upgrade

- Action required: none.
- Rollback: Compatible with 0.60.1 storage and configuration.

## [0.60.1] - 2026-12-27

### Fixed

- Preserve the market database when a lock or inspection error prevents synchronization. Recognized older caches keep their tables during initialization. Unknown formats stop the sync for inspection.

### Upgrade

- Action required: none.
- Rollback: Compatible with 0.60.0 storage. Suspend market writes before rolling back because the earlier worker can discard a locked cache.

## [0.60.0] - 2026-12-27

### Added

- Market responses identify the price basis. Charts and company briefs report `adjusted_unavailable` when providers mix incompatible price histories.

### Fixed

- Prevent a stock split from appearing as a price loss when providers disagree about whether they have already adjusted prices. Require eod-market-data 0.13.6 or later to preserve history during incomplete split refreshes.

### Upgrade

- Action required: none.
- Rollback: Compatible with 0.59.0 storage. Older readers can display incorrect changes for mixed price histories.

## [0.59.0] - 2026-12-26

### Added
- Check a value against previously extracted numeric tokens with `filings_library.financials.number_occurs_in_tokens` (#37).

### Fixed
- Validate repeated observations from the same filing section without parsing its numbers for every observation (#37).

### Upgrade
- Action required: none.
- Rollback: compatible with 0.58.2.

## [0.58.2] - 2026-12-26

### Fixed
- Show how a confirmed publication time changes the calendar and how to read a quarterly comparison. Include a local example for comparing two short filing excerpts with the existing Python package.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.58.1.

## [0.58.1] - 2026-12-26

### Fixed
- Show how to verify a call time separately from a results date with a runnable example. Clarify what a fresh install provides and how to enable date discovery, calendar subscriptions and filings research.
- Document all 13 earnings tools and four prompts for MCP clients.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.58.0.

## [0.58.0] - 2026-12-24

### Added
- Bank comparisons can use dated group capital requirements and Pillar 3 disclosures from regulatory archives, including workbook tables. Calculated headroom identifies the binding capital constraint and distinguishes pro forma results.
- Trailing ordinary profit can use accrued AT1 coupons when annual and comparative interim disclosures reconcile. The calculation shows the source of each adjustment.

### Fixed
- Interim ordinary equity can support ROE independently of the last full tangible book value. A reconciled current balance sheet can replace an older intangible deduction.
- A more precise regulatory CET1 percentage can replace a rounded verified ratio when capital and risk-weighted assets match on the same date.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.57.0.

## [0.57.0] - 2026-12-23

### Added
- Bank valuations now show the source and date of trailing ordinary earnings, opening tangible book dates and the number of eligible banks for each comparison median.
- Capital disclosures distinguish regulatory and pro forma ratios, arithmetic reconciliation and holding companies without a group requirement. Where supported, headroom accounts for the tightest capital tier.

### Fixed
- P/E and zero-growth implied cost of equity use the same profit attributable to ordinary shareholders after AT1 distributions. The yield divides that profit by market capitalization in the reporting currency. Missing or nonpositive earnings leave the yield blank.
- Equity returns require comparable balances one year apart. Interim PDF balance sheets match comparative dates by column position.
- The comparison workbook respects the selected scope and preserves withheld values, sources and medians.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.56.0.

## [0.56.0] - 2026-12-23

### Added
- Bank comparisons can use quarterly group equity disclosures from results PDFs, workbooks and standalone 6-K reports when they reconcile to the previous annual report.
- Bank comparisons distinguish phased-in and fully implemented CET1 ratios, flag issuer estimates and show reported MDA headroom including disclosed capital shortfalls.

### Fixed
- Implied cost of equity stays blank when the earnings date differs from the balance sheet date. Both dates appear in the comparison.
- The PDF reader recognises pound and euro unit headings and distinguishes a continued section from a continued balance sheet.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.55.1.

## [0.55.1] - 2026-12-23

### Fixed
- Bank valuations now include net intangible assets disclosed in a matching French annual report note when the balance sheet groups them with tangible assets. If the split is unclear, tangible book value stays blank.
- Bank valuations no longer treat reported total equity as ordinary book value when the equity breakdown is unavailable.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.55.0.

## [0.55.0] - 2026-12-23

### Added
- A bank's balance sheet shows perpetual capital (AT1) that the bank tags inside its equity.

### Fixed
- Perpetual capital that a bank prints inside shareholders' equity, as French banks do, is taken out of its book value. It comes from the statement of changes in equity of the annual report. A bank's newest report is read once more for it.
- Names in the bank chart no longer cover each other, and the chart uses the full width. Where there is no room, followed banks keep their names and the others show theirs on hover.
- The bank comparison no longer widens the whole page on a phone; only its table scrolls.
- Perpetual capital is also recognised under the name "Other equity instruments", as Greek banks use it, and on the Spanish line for equity instruments other than capital.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.54.2.

## [0.54.2] - 2026-12-23

### Changed
- Workbook selection uses the dates in the financial statements. More group balance sheets are recognised, including separate assets and liabilities tabs when their totals reconcile. The latest usable income statement can come from another edition.
- An abbreviated balance sheet that omits previously disclosed AT1 or minority interests no longer replaces a complete book value. Comparisons explain which date was retained and flag any use of prior annual intangibles.
- Stored workbooks are checked once on the next sync. Unchanged editions reuse the result.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.54.1.

## [0.54.1] - 2026-12-23

### Changed
- Parsed PDF, HTML and workbook figures are checked each time they are read. A stored verification label alone cannot establish accuracy. Figures lacking corroboration remain visible as unverified.
- Comparisons with filed data respect currency, reporting basis and period end. Balance-sheet and capital arithmetic also needs independent evidence of monetary scale. Standalone interim statements retain their own checks.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.54.0.

## [0.54.0] - 2026-12-23

### Changed
- Bank comparisons and company valuations show the latest dated CET1 ratio and its verification status. The Excel comparison includes the ratio's own period, end date and verification, plus the assessment of MDA headroom.
- MDA headroom requires a threshold on the same date and reporting basis as the ratio. The equity bridge uses capital for the balance-sheet date. Calculating capital from risk-weighted assets also requires matching dates and compatible reporting bases.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.53.9.

## [0.53.9] - 2026-12-23

### Changed
- For a peer nobody follows, the annual report is stored as a link to it. Its figures come in small files of their own, but waited for a report of often 100 MB that the slow index did not always deliver. When someone follows the company, the report takes the place of the link.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.53.8.

## [0.53.8] - 2026-12-23

### Changed
- The document reader reads each file in a process of its own, one at a time. Memory no longer adds up over many reports, and a file that needs too much ends its own process instead of the service.
- Pictures and fonts carried inside a report are dropped before it is read. The text stays the same, and the largest reports need about half the memory.
- A file that cannot be read, or that equals a stored document, is fetched again after a week instead of in every pass. `documents_skipped_resting` counts them.

### Fixed
- A bank's profit for the period, printed below a "Net equity" that leaves it out, is no longer taken for its book value.
- Figures from the ESEF index stay when the report itself is not stored. They were removed again right after they were written, so a company could show an older year than its newest one.
- One company whose list the index does not deliver no longer counts three times, which made the index rest for all others.
- A statement that names its own unit is not scaled a second time when the balance sheet beside it has to be. Statements read from HTML tables are read again once.
- Accumulated losses beside shareholders' funds are deducted from book value also when they are twice the minority interests.
- Results that the exchange already lists are not estimated again while the issuer's own page has not been read yet.
- An ASX notice that names a future results date is no longer taken for the results.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.53.7.

## [0.53.7] - 2026-12-23

### Fixed
- Every request to the ESEF index is repeated on its own. The statements of a report come in several requests, and one dropped request used to cost all of them.
- Peers load the reports of two years, and the detailed statements of the newest one, which also states the year before.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.53.6.

## [0.53.6] - 2026-12-23

### Security
- A crafted PDF of 100 KB from an issuer's site could take over 1 GB of memory while its text was read (GHSA-vxwm-8m4v-3m2w). `pypdf` 7.2 or later is now required.
- `lxml` 6.1 or later is now required, and `dnspython`, `soupsieve` and `opentelemetry-api` are updated in the lock.

### Fixed
- Text read from a PDF no longer has stray spaces inside words and dates, which hid some dates or cut off their first digit.
- Quotation marks, dashes and bullets in older HTML filings are read as such instead of as control characters. Filings already stored keep their text.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.53.5.

## [0.53.5] - 2026-12-23

### Fixed
- Tables read from a tagged annual report are held against the total assets the issuer tagged. They are scaled when the report names its unit elsewhere, and left out when they do not agree. Figures in millions could be taken for single euros.
- Equity that does not fit the size of the tagged balance sheet is not used for a valuation.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.53.4.

## [0.53.4] - 2026-12-23

### Fixed
- An estimated results date never falls before the end of the period it is about. Estimates count from the last known results day, not from other notices a foreign issuer files with the SEC.
- A company has one estimated results date. A new estimate replaces the earlier one instead of appearing beside it; wrong ones go with the next research sweep.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.53.3.

## [0.53.3] - 2026-12-23

### Fixed
- Shareholders' equity added up from its parts recognises Italian names for the year's profit and for interim dividends. If no line for the year's profit is found, no book value is shown instead of one that is too low.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.53.2.

## [0.53.2] - 2026-12-23

### Changed
- Companies on US annual and quarterly forms are no longer looked up in the ESEF index, which does not hold them.

### Fixed
- One failed request no longer keeps the ESEF index unasked for an hour, which could last from pass to pass, so that no company got its list. The index is left alone for 15 minutes after three companies in a row got no answer.
- Annual figures read before are read again by the present rules while the index is silent, and copies from another language version of the same report no longer compete with them.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.53.1.

## [0.53.1] - 2026-12-23

### Fixed
- The parts of a line that covers buildings, equipment and intangible assets together no longer count as intangible assets.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.53.0.

## [0.53.0] - 2026-12-23

### Changed
- Bank Comps opens from lines the worker stores after each company instead of recomputing every company on each visit.
- A dropped request to the ESEF index is repeated twice before the index counts as silent.

### Added
- Peer groups: companies kept for comparison that nobody follows. `earnings-watch peers sync GROUP FILE` sets a group's members. Peers appear in Bank Comps, in their own list on the Companies page and in the filings tools when named; they never enter a watchlist, the Latest feed, alerts, calendars, transcription or the daily research sweep. See `docs/OPERATIONS.md`.
- Bank Comps can be limited to followed banks. A bank whose newest balance sheet is over 16 months old shows no valuation.
- `filings_list_companies` and `filings_search` take `include_peers`.

### Fixed
- Reports without a publication date but with a known period are read; before, their statements were left out.
- Shareholders' equity of banks that print no total (the Italian layout) now includes the year's profit and deducts interim dividends and treasury shares; perpetual capital instruments no longer count as ordinary equity.
- Net income of European issuers is the shareholders' part, as in their own headlines and in US filings; before, the part of minority owners could be included, which overstated returns and understated P/E.
- Report packages the ESEF index lists but does not deliver are asked for again and reported as missing.
- Intangible assets under their own names (software, or beside separate goodwill) are deducted from tangible book value. When they are unknown, no tangible book value is shown; before, the full book value stood in for it.
- A PDF table whose column dates are impossible or repeated is dropped whole, and a date in the table's title is no longer taken for a column. Nine-month or quarterly figures could be stored under the wrong period.
- An interim report on three or nine months is no longer labelled a half or full year.
- A bank whose balance sheet detail is still missing is valued on its newest year's profit, not its oldest.
- Exchange rates are loaded by the scheduled market update, so valuations across currencies work.

### Upgrade
- Action required: none. The table for peers is added with the first `peers sync`.
- Rollback: compatible with 0.52.2, which ignores peers.

## [0.52.2] - 2026-12-22

### Changed
- A filings pass asks the ESEF index once a day per issuer instead of three times per pass, and leaves it alone for an hour when it does not answer. The last known list stays in use.
- Links from the calendar are sorted with one address lookup per host. Downloads still check every address.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.52.1.

## [0.52.1] - 2026-12-22

### Changed
- The filings sync reports the seconds spent per company and source.

### Fixed
- The company's forecast for the next quarter is also read from releases that arrive through the calendar, which the newest ones usually do.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.52.0.

## [0.52.0] - 2026-12-22

### Added
- Unverified quarterly bank figures show the line of the bank's own results release that prints the same number (`release_match`). They stay unverified. See `docs/FINANCIALS.md`.

### Fixed
- Results releases whose SEC index entry repeats the filing date are labelled with the quarter they report on, not the running one.
- Guidance under a heading for another year, a segment or a non-GAAP measure is not read as the company's revenue guidance.

### Upgrade
- Action required: none. Stored releases are labelled again once at start, and workbooks are compared with releases on the first pass.
- Rollback: compatible with 0.51.0.

## [0.51.0] - 2026-12-22

### Added
- **Own guidance**: for US issuers the latest results say whether revenue was above, within or below what the company had guided a quarter earlier, and show its range for the next quarter, each with the sentence it was read from.
- Quarterly headline figures of foreign issuers that publish interim reports as 6-K tables, although they tag only their annual reports. A report must agree with the tagged year end, and its figures are never combined with other documents.
- Results releases with free file names are found through the exhibit types on the SEC index page.

### Upgrade
- Action required: none. The filings worker downloads the missing releases and reads stored 6-K reports over the first passes.
- Rollback: compatible with 0.50.0, which shows the added figures but may combine them with annual values.

## [0.50.0] - 2026-12-22

### Changed
- Update the locked `eod-market-data` in the worker image from 0.2.1 to 0.12.0. Stored prices and adjusted series are unchanged.

### Added
- **Latest results** at the top of the financials page and in `earnings_company_brief`: the newest quarter or half year against the same period a year earlier, with the segments that moved revenue and a note when a later report is already published. See `docs/FINANCIALS.md`.
- Operating measures from the issuer's own SEC tags: remaining performance obligations, deferred revenue, purchase commitments and inventory by stage.
- Results events link the SEC release and the periodic report of the same quarter when the issuer's site gave none.

### Fixed
- Calculated quarters, margins, free cash flow, gross profit and pre-provision profit are `verified` only when every input is. Free cash flow, margins and profits are no longer calculated from lines of different periods.
- A dividend raised "from the prior quarterly dividend of $1.73" is stored with the declared amount, and a count of stockholders of record is no longer read as a dividend.
- Add up a regular and a special dividend on the same ex-date instead of keeping only one, and reject conflicting same-day actions.
- Fiscal labels such as `Q3FY2026` are read as the quarter, not the year.

### Upgrade
- Action required: none. The filings worker reads stored announcements for dividends again on its first pass.
- Rollback: compatible with 0.49.0. The market database gains one table that 0.49.0 ignores.

## [0.49.0] - 2026-12-22

### Changed
- MCP `filings_statements` no longer repeats every row under `statements`; use `rows`. The concise company brief moves `unit` from each cell to its row and leaves out per-cell provenance.
- Tentative issuer dates are labelled "Issuer date, not final".

### Added
- **Segments tab**: revenue and operating income by segment, product and region from SEC XBRL, nested and ordered as the issuer's own tables, with share, growth, margin and a tie-out to the reported total. Also included in `filings_statements` and `earnings_company_brief`.
- `withheld` in financial statements lists figures that were left out on purpose, with a reason. See `docs/FINANCIALS.md`.
- `earnings_status` reports `last_full_sweep`.
- Results events show the issuer's own release, presentation, filing and databook, matched by fiscal period.

### Fixed
- **Wrong figures labelled `verified`**: spreadsheet figures could come from a division, a change column or the wrong unit. Group figures are now read from explicit layout signals, and `verified` is earned by matching filed XBRL or by arithmetic within the document.
- **Nightly check**: one failing issuer site no longer stops the check of every other company, and a missed night is caught up.
- **Dividends**: preferred-stock amounts and dates are no longer attributed to the common dividend, and an entry needs a quote that states an ex, record or payment date.
- An annual report publication no longer moves or disputes the results date.
- Re-reading the same facts no longer creates event revisions.
- Price reactions use the session in which the market could react, from the release clock or the regulator's acceptance time, on the listing venue's calendar.
- `earnings_get_events` accepts the dividend ids returned by `earnings_upcoming` and returns the events it found when others are unknown.
- 6-K filings carry the title, type and period stated in their text; data supplements count as published results and periods before a listing are not overdue.
- Assets and equity of issuers that file under US GAAP and IFRS are no longer mixed in one column.

### Upgrade
- Action required: none. The filings worker rebuilds stored spreadsheet figures, dividends and 6-K titles once from retained originals; allow a few minutes on the first pass. SEC segment data fills in over the next passes.
- Rollback: compatible with 0.48.3. No schema change; the older version reads the rebuilt rows.

## [0.48.3] - 2026-12-14

### Security

- Upgrade `pillow` from `12.3.0` to `>=13.0.0` (`<14`) to address CVE-2026-112393 and related Pillow CRITICAL CVEs.

### Upgrade

- Action required: none.
- Rollback: compatible with previous version.

## [0.48.2] - 2026-12-12

### Fixed
- Resume the selected filing or company through browser sign-in and respect explicit logout on session expiry.

### Upgrade
- Action required: none.
- Rollback: compatible. Restore 0.48.1 with its locked dependencies.

## [0.48.1] - 2026-12-04

### Fixed
- **Derived Bank NPL Ratio**: Derived `npl_ratio_pct = npl_gross / loans_and_advances` in `build_ratios_and_valuation_inputs()` when reported `npl_ratio` is absent (immediately restoring NPL ratio for banks that publish gross NPEs without a headline ratio).
- **UK & French Bank Asset-Quality Extraction (`llm-bank-aq-2`)**: Expanded `_AQ_KEYWORD_RE` and the asset-quality extraction prompt to match UK IFRS 9 (`credit-impaired`, `gross carrying amount`) and French/German (`gross doubtful outstandings`, `doubtful loans`, `defaulted exposures`) disclosures, bumping `BANK_AQ_EXTRACTOR_VERSION` to `"llm-bank-aq-2"`.
- **First-Paint Bank Subtab Order**: Exposed `"template"` (`"bank"` / `"corporate"`) in `service.status()` (`/api/companies`) and checked `activeComp?.template === "bank"` in `app.js` so banks render `Capital, Ratios & Valuation` before `Cash Flow` on first paint without flashing corporate tab order.

### Upgrade
- Action required: None.
- Rollback: Compatible with v0.48.0.

## [0.48.0] - 2026-12-04

### Added
- **Bank Liquidity & AT1 Extraction (`llm-bank-capital-2`)**: Extended the bounded Tier 3 bank capital extractor (`BANK_CAPITAL_METRICS`, keyword selector, prompt, and >100% liquidity ratio normalization) to extract `lcr`, `nsfr`, and `at1_coupon` alongside `cet1_mda_requirement` from already-ingested bank filings.
- **Bank P&L Sanity Checks & Comps Warning Badge**: Added 3 deterministic bank statement checks (`bank_cost_to_income_sanity`, `bank_ppp_tieout`, `bank_ni_period_freshness`), exposed `warn_count` and `warn_messages` in `/api/banks/comps`, and rendered a compact warning badge + tooltip on Bank Peer Comps rows.
- **Bank Peer Comps `.xlsx` Export**: Added `GET /api/banks/comps/export/xlsx` (`build_bank_comps_xlsx`) and an **Export .xlsx** button in Bank Peer Comps producing a 2-tab workbook (`Bank Comps` with live `=MEDIAN(...)` and Implied CoE formulas, plus `Checks`).

### Upgrade
- Action required: None (optional one-shot `extract-bank-capital` backfill populates new `lcr`/`nsfr`/`at1_coupon` observations on existing banks).
- Rollback: Compatible with v0.47.2.

## [0.47.2] - 2026-12-04

### Fixed
- **Bank OpEx accuracy**: Removed partial G&A sub-line concepts (`AdministrativeExpense`, `GeneralAndAdministrativeExpense`) from total `operating_expenses` ESEF mapping and filtered them out for bank templates so full Staff + G&A + D&A operating expenses from the P&L tree win (fixing artificially low C/I ratios).
- **Bank-of-Italy P&L extraction**: Normalized curly apostrophes (`\u2019`) and added Bank-of-Italy bottom-line P&L labels (`Income (Loss) before tax from continuing operations`, `Taxes on income from continuing operations`, `Parent Company's net income (loss)`, `Net income (loss)`) with parent-attributable priority over group net income.
- **Digital bank credit-book CoR & LDR**: Combined `CreditCardReceivables` with `LoansAndAdvancesToCustomers` into `total_customer_credit` in the bank BS bridge so Cost of Risk (bps) and Loan-to-Deposit ratio use the full customer credit book as the denominator.

### Upgrade
- Action required: None.
- Rollback: Compatible with v0.47.1.

## [0.47.1] - 2026-12-04

### Fixed
- `filings_library/financials`, `service`, & `databook_extract`: prevent bank EBIT / Operating Profit rows (`ProfitLossFromOperatingActivities`, `Operating result`, French `Operating income`) from substituting for Total Operating Income / Net Banking Income when computing bank Cost/Income and Operating Jaws.
- `filings_library/financials`: fall back LTM bank Equity/TBV bridge to the latest full-year BS bridge when an interim BS bridge is absent, restoring LTM RoE/RoTBV.
- `filings_library/financials`: expand `extract_bank_pnl_from_tree()` with IFRS/bank concept matching, Bank-of-Italy numeric row-prefix stripping, derived Total Operating Income (`NII + Noninterest Income`), and derived Operating Expenses (`OpInc - PPP` or `Staff + G&A + D&A`).

### Upgrade
- Action required: none.
- Rollback: compatible with `0.47.0` (zero schema changes).

## [0.47.0] - 2026-12-04

### Added
- `filings_library/financials`, `service`, `esef_facts`, `databook_extract`: add read-time bank P&L tree fallback (`extract_bank_pnl_from_tree`) and expand ESEF/databook aliases for bank operating income, expenses, regulatory charges, AT1 coupons, LCR, and NSFR.
- `filings_library/financials`: upgrade bank ratios to average opening/closing denominators (RoE, RoTBV, RoA, RoRWA, CoR), post-AT1 ordinary profit numerator, sign-normalized C/I, Operating Jaws (`pp`), LDR, RWA density, MDA headroom (`bps`), CoR (`bps`), separated Issuer-Reported (APM) rows, and Valuation card `P/E (LTM)`, `TBV/share`, and `Implied CoE (g=0%)`.
- `earnings_watch/connections` & `filings_library/web_static`: demote Cash Flow tab for banks, promote Capital/Ratios subtab, relabel `% Rev` to `% OpInc`, add native `bps`/`pp` formatting, and add `GET /api/banks/comps` + Bank Comps workspace view with sortable peer table, medians, and P/TBV vs. RoTBV OLS scatter plot.

### Upgrade
- Action required: none.
- Rollback: compatible with `0.46.6` (zero schema changes).

## [0.46.6] - 2026-12-03

### Fixed
- `filings_library/web_api`, `pdf_proof`, & `web_static`: support European dot-thousands and comma-decimal number formats (`10.183`, `1.234,56`) during iXBRL fact location, PDF bbox matching, and Source Proof highlighting, resolving historical Italian/European ESEF filings where extension QNames were renamed.

### Upgrade
- Action required: none.
- Rollback: compatible with `0.46.5` (zero schema changes).

## [0.46.5] - 2026-12-03

### Fixed
- `filings_library/financials`: filter `bank_bs_bridge` keys merged into `ratios_periods` by periodicity (`FY*` only in `annual` and `combined` modes, interims only in `quarterly`) and index `by_mp` across all `ratios_periods` so older `FY` bridge columns retain Capital and Asset Quality values.
- `filings_library/financials`: only fall back to historical interims in `combined` mode when `latest_annual` is empty, preventing completed-year `Q1..Q4` columns from duplicating `FY` right after an annual filing.
- `filings_library/databook_extract`: extend sheet-wide monetary scale calibration to `bs` and `pnl` sheets (`>5T` non-KRW/JPY guard for `"bn"` headers over raw millions) and filter `% Chng`, `Adjustments`, and `Non-GAAP Adjusted` sub-columns under merged date headers so `GAAP Reported` values are preserved.

### Upgrade
- Action required: none.
- Rollback: compatible with `0.46.4` (zero schema changes).

## [0.46.4] - 2026-12-03

### Fixed
- `filings_library/esef_statements`: prune stale sibling `ESEF` statement trees for the same `(source_key, period_end)` once the active English tree is current so dual-package filers never retain outdated non-English sibling trees.
- `filings_library/pdf_statements`: include existing cached PDF statement trees beyond `max_filings` in `sync_pdf_statement_trees_for_company` so extractor version bumps upgrade older annual and interim reports cleanly.

### Upgrade
- Action required: none.
- Rollback: compatible with `0.46.3` (zero schema changes).

## [0.46.3] - 2026-12-03

### Fixed
- `filings_library/web_static`: preserve exact `rowKey` when hydrating `?proof=...` deep links so a direct proof link never snaps to the first row of the same filing.
- `filings_library/web_api`: fall back to scaled numeric + period-year matching across iXBRL anchors when an ESEF issuer renamed an extension QName in a historical filing.

### Upgrade
- Action required: none.
- Rollback: compatible with `0.46.2` (zero schema changes).

## [0.46.2] - 2026-12-03

### Fixed
- `filings_library/pdf_statements` (`pdf-layout-8`): detect untitled/landscape Statement of Changes in Equity pages (`_is_equity_changes_page`) so multi-page Balance Sheet extraction stops cleanly instead of ingesting equity-rollforward rows.
- `filings_library/esef_statements` (`2.1.1`): deduplicate `esef_json_cache` by `period_end` before applying `max_filings` so dual-package filers rebuild all historical years; normalize Greek/Cyrillic Latin homoglyphs and glued finance typos before humanizing extension QNames.
- `filings_library/statement_stitcher`: merge cross-year extension renames that share an unambiguous normalized English label even when `parent_concept` differs across taxonomies, without collapsing repeated sub-lines within a filing.
- `filings_library/web_static`: constrain `.company-row` left column with `min-width: 0; flex: 1`, `flex-shrink: 0` on `.company-row-right`, and `overflow-x: hidden` on `.company-list` so long company names truncate cleanly with ellipsis instead of clipping price/badges.

### Upgrade
- Action required: none.
- Rollback: compatible with `0.46.1` (zero schema changes).

## [0.46.1] - 2026-12-03

### Fixed
- `filings_library/financials`: deduplicate `YYYY-H1` against `YYYY-Q2` (merging H1-only point-in-time balance-sheet/capital observations onto `Q2` while preserving semi-annual-only reporters and `H1` `6M` flows for LTM) and prevent `bank_bs_bridge` `YYYY-Q4` entries from duplicating `FY{YYYY}` in `ratios_periods`.
- `filings_library/financials`: propagate point-in-time capital & asset-quality metrics (`is_flow=False`: CET1 Capital, NPL/NPE ratio, NPL coverage, Stage 2, allowances) from `as_of_period` into `LTM` snapshots without copying flow `cost_of_risk`; add `cet1_ratio * rwa` fallback for `cet1_capital` in the ratios table.
- `filings_library/databook_extract`: emit `duration="instant"` for point-in-time capital ratios, add punctuation-tolerant alias matching, and add standard bank asset-quality & RWA aliases (`npe ratio`, `npl ratio`, `npl coverage ratio`, `cost of risk`, `rwa (end of period)`).

### Upgrade
- Action required: none.
- Rollback: compatible with `0.46.0` (zero schema changes).

## [0.46.0] - 2026-12-03

### Added
- `filings_library/pdf_proof` & `worker`: separate worker pass (`sync_pdf_proof_artifacts_for_company`) pre-rendering 150 DPI WebP statement pages and CropBox-normalized `pdftotext -bbox-layout` word indices into CAS (`ArtifactKind.PDF_PAGE_WEBP`, `ArtifactKind.PDF_PAGE_BBOX`).
- `filings_library/web_api` & `web_static`: serve pre-rendered PDF page WebP images via `GET /api/documents/{document_id}/raw?page=N&format=webp`, return row-label and period-year disambiguated bounding boxes on `/section?locate=1`, and render a **Page Image** view mode with an amber CSS bounding-box overlay and session cache in the Source Proof dock.

### Fixed
- `filings_library/store` & `financials`: join `documents.form_family` in `list_financial_observations()` and rank audited `annual_report` observations ahead of later unaudited quarterly comparative columns in `_observation_rank()` (while preserving newer audited Annual Report restatements).
- `filings_library/esef_statements`, `esef_facts`, & `sec_statements`: keep ESEF As-Reported statement labels in English for non-English-only filers (e.g. `_lab-de.xml`, `_lab-it.xml`) and dual-package filers by filtering `parse_label_linkbase()` on `xml:lang="en"`, dropping non-English linkbase fallbacks, preferring English packages per period and probing sibling packages for `_lab-en.xml`, expanding `IFRS_STANDARD_LABELS`, sentence-casing/segmenting extension QNames, and bumping `ESEF_TREE_EXTRACTOR_VERSION` to `2.1.0` so cached ESEF statement trees rebuild automatically on sync.

### Upgrade
- Action required: none (existing PDF statement pages backfill automatically on the next worker sync cycle).
- Rollback: compatible with `0.45.1` (zero schema changes).

## [0.45.1] - 2026-12-03

### Fixed
- `filings_library/web_api` & `web_static`: serve fact-anchor location via `GET /api/documents/{document_id}/section?locate=1` so the Source Proof dock resolves SEC iXBRL and Databook cell anchors cleanly through the edge path allowlist.

### Upgrade
- Action required: none.
- Rollback: compatible with `0.45.0` (zero schema changes).

## [0.45.0] - 2026-12-03

### Added
- `pdf_statements` (`pdf-layout-7`): Extract pre-IPO audited annual financials (`FY2022`–`FY2024`) from HKEX `GLOBAL OFFERING` Appendix I Accountant's Report PDFs via mixed-duration column detection (`12M` + `6M`/`9M`/`8M`), emitting audited FY-end columns after full-table calculation tie-out so recent HKEX IPO issuers display full historical financials alongside post-IPO filings (`Fixes #30`).
- `filings_library/extractor/html_ixbrl` & `web_api`: deterministic per-document iXBRL fact-anchor index (`extract_ixbrl_fact_anchors`) and `GET /api/documents/{document_id}/locate-fact` resolving SEC/ESEF facts to exact chunk-relative `(table_idx, row_idx, col_idx)` coordinates and matching Databook Excel floats with rounding tolerance.
- `filings_library/statement_stitcher` & `sec_statements`: preserve `fact_id`/`context_ref` from SEC XBRL instances and emit `sources[]` provenance entries on stitched cells (including `is_comparative` and derived operands).
- `filings_library/xlsx_export`: embed deep-link viewer hyperlinks (`build_viewer_url`) on numeric cells in exported Standardized and As-Reported `.xlsx` workbooks.
- `filings_library/extractor/xlsx_extract`: align sheet column cap from 50 to 80 to match `databook_statements.py`.

### Fixed
- Stripped HKEX printer `\u045e` dot-leader glyphs, made `_SPACE_MINUS_RE` fallback-only for tight 5-column nil dashes, extended wrapped/singular BS section headers (`NON-CURRENT LIABILITIES`, `Non-current liability`, `DEFICIT`) and canonical P&L/BS label patterns (`year/period`, `Gross (loss)/profit`, `TOTAL EQUITY - DEFICIT`), and prevented `offering` trees from vetoing post-IPO periodic reports in `statement_stitcher.py`.

### Upgrade
- Action required: none.
- Rollback: compatible with `0.44.0`.

## [0.44.0] - 2026-12-03

### Added
- `filings_library/web_static`: resizable bottom-dock Source Proof drawer on the Financials tab (with `?proof=...` URL sync, printed-vs-displayed reconciliation strip, provenance chip, comparative-filing badge, clickable derived operand chips, and arrow-key + `Esc` keyboard audit navigation).
- `filings_library/web_static`: render `pdftotext -layout` PDF pages in `<pre class="pdf-layout-pre">` with exact printed-token row highlighting (no comma-splitting) and Markdown pipe-table row/cell highlighting; append `#page=N` to raw PDF iframe URLs and `Open PDF p. N ↗` links.
- `filings_library/statement_stitcher`: preserve `printed_value`, `source_scale`, `form_type`, `filing_date`, and `filing_period_end` on stitched cells, and retain `locator` + derived `components` on standalone quarterly cash-flow cells.

### Upgrade
- Action required: none.
- Rollback: compatible with `0.43.4` (zero schema changes).

## [0.43.4] - 2026-12-03

### Fixed
- `html_statements.extract_html_statement_tree()` (`html-table-3`) now prefers audited full-year tables over condensed/interim tables when an HTML prospectus (`424B4`/`F-1`/`S-1`) contains both, and merges non-overlapping interim periods into the primary statement tree so both annual (`FY2023`–`FY2025`) and interim (`Q1`) cadences survive (fixes SK hynix `424B4` Annual P&L and FY2024 BS).

### Upgrade
- Action required: none.
- Rollback: compatible with `0.43.3`.

## [0.43.3] - 2026-12-03

### Fixed
- `filings_library/web_static`: format `unit="ratio"` and `"%"` cleanly as percentages in the Standardized table and chart axis (fixes `ratio 0.00` rounding on Cost of Risk and CET1 ratios).
- `filings_library/service`: never let a stale cached `databook_xlsx` `corporate` mapping override detected bank observations (`statement="capital"` or bank signal metrics), restoring bank valuation and Capital & Asset Quality panels for issuers with historical corporate mappings.
- `filings_library/financials`: bridge Q4 instant capital snapshots to same-year FY balance sheets, and surface a dated CET1 ratio tile and memo without fabricating cross-date regulatory adjustments when BS and CET1 dates differ.
- `filings_library/databook_extract` & `financials`: inherit workbook/dominant reporting currency for blank-currency monetary capital observations.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.43.2 (zero schema changes).

## [0.43.2] - 2026-12-03

### Fixed
- `filings_library/pdf_statements`: match `Condensed Consolidated Interim Statement of ...` headings (`pdf-layout-6`) so ASX/IFRS half-year interim financial reports (e.g. Emeco 1H25/1H26) extract P&L, Balance Sheet, and Cash Flow cleanly.
- `filings_library/html_statements`: match `Consolidated Statements of Comprehensive Income (Loss)` headings (`html-table-2`) so K-IFRS 424B4 annual P&L statements (e.g. SK hynix FY23–FY25) extract cleanly.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.43.1 (zero schema changes).

## [0.43.1] - 2026-12-03

### Fixed
- `filings_library/databook_statements`: extract consolidated Income Statement (`pnl`) trees alongside Balance Sheet (`bs`) from `.xlsx` investor databooks (`databook-stmts-3`), supporting Col-B labels, horizontal `Group` block scoping, standalone `3M` quarter filtering, and running-subtotal calculation checks. Unlocks `Income Statement -> Quarterly` for EU banks while keeping `Annual` anchored on statutory ESEF XBRL via taxonomy coherence.
- `filings_library/web_static`: deduplicate the Financials/Filings header yield chip (suppress the generic `Yield` chip when valuation already renders a yield chip), standardize the fallback chip label to `Div Yield`, and label buyback-only shareholder yield as `Buyback Yield` instead of `Total Yield`.
- `earnings_watch/connections`: read the actual `get_company_capital_returns()` keys (`dividends`, `amount`, `declaration_date`) in the bank dividend-yield fallback so issuers without market-provider dividends (e.g. UK `.L` banks) populate cash dividend yield and Total Yield.
- `filings_library/statement_stitcher`: filter out non-anchor-taxonomy trees in quarterly mode so historical ESEF annual reports outside a databook's window do not append trailing Q4-only columns or orphaned IFRS rows.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.43.0 (zero schema changes).

## [0.43.0] - 2026-12-03

### Added
- `filings_library/web_api`, `service`, `web_static`: add `?max_periods=` support (cap 24, defaulting to 16Q as-reported / 20Q standardized & XLSX exports), two-tier year-grouped quarterly table headers (`2023 | 2024 | 2025 | 2026 YTD`) with FY vertical dividers, latest-column highlight, export-safe CSV/Excel copy, dense `>8`-column layout with sticky-column scroll shadow and auto-scroll-right in `Old → New` order, compact `2Y (8Q) / 4Y (16Q) / All` range slicer, empty-quarterly CTA to Standardized, and chart x-axis tick thinning.

### Fixed
- `filings_library/statement_stitcher`: anchor quarterly mode on `databook` when no `quarterly_report`/`interim_report` exists, enforce taxonomy coherence across Q1–Q4 so annual ESEF reports do not split databook/PDF quarterly balance sheets into checkerboard rows, and suppress fake `FY → Q4` relabeling on annual-only balance sheets.
- `filings_library/financials` & `databook_statements`: backfill Standardized quarterly BS/capital Q4 instants from FY-end observations when a quarterly series exists, pass `filed_date` into databook BS header parsing, and raise `max_cols` to 80.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.42.0 (zero schema changes).

## [0.42.0] - 2026-12-03

### Added
- `filings_library/financials` & `web_static`: add Bank Asset Quality metrics (`npl_coverage_ratio`, `npl_gross`, `npl_ratio_net`, `stage2_loans`, `loan_loss_allowances`), derived `Asset Quality` ratios (`npl_ratio_pct`, `npl_coverage_pct`, `cost_of_risk_pct`, `stage2_ratio_pct`, `allowance_to_loans_pct`), Bank Valuation card tiles (`NPL / NPE Ratio`, `Cost of Risk`), and deterministic `bank_npl_ratio_tieout` / `bank_npl_coverage_sanity` checks with safe >100% coverage handling.
- `filings_library/llm_financials` & `cli`: add bounded, cached Tier 3 `extract_bank_asset_quality_for_company()`, `filings-library backfill-asset-quality` CLI subcommand, and automatic `EARNINGS_MODEL_HUB_URL` / `EARNINGS_MODEL_KEY_FILE` runner wiring for Tier 3 CLI backfills.

### Upgrade
- Action required: none (run `filings-library backfill-asset-quality` to populate bank asset quality rows across existing databooks/filings).
- Rollback: compatible with 0.41.0 (zero schema changes).

## [0.41.0] - 2026-12-03

### Added
- Deterministic Tier-2 statement tree projection (`filings_library.tree_projection`) mapping verified `pdf_layout` and `sec_html_table` statement trees into `financial_observations` (`pdf_tree` / `html_tree`) with atomic per-document replacement, unlocking Standardized statements, Ratios & Valuation, and `filings_statements` / `earnings_company_brief` MCP parity for HKEX, ASX, and non-XBRL issuers (#31).
- API provenance & cadence fields (`has_as_reported`, `financials_source`, `period_scheme`) in `FilingsService.status()` and `connections.py`, plus `FIN` vs `XBRL` rail badges and `Annual | Interim` cadence labels for half-year reporters in the Web UI (#31).

### Fixed
- Fixed `_SPACE_MINUS_RE` nil-dash column-gluing, month-year day-of-month regex corruption (`December 2025` / `September 2025` / `March 2026`), Q3 `"January to September"` 9M duration detection, annual report footer matching, and Balance Sheet continuation-page / completeness gating in `pdf_statements.py` (`pdf-layout-4`) (#31).
- Normalized `RMB` to ISO `CNY` in `printed_numbers.py` and `store/market.py` `read_fx_rate()` so HKD market cap to CNY financial statement FX conversion succeeds (#31).
- Added fail-closed zero-debt valuation guard in `financials.py` for `pdf_tree` / `html_tree` balance sheets lacking debt lines, IFRS negative tax expense sign normalization for ROIC, and fixed the Web UI empty-periodicity fallthrough trap (#31).
- Hardened EU bank Excel databook extraction (`databook_extract.py`): preserve per-row flow vs instant durations on mixed Key Financials sheets, parse `9M`/`6M` and ordinal/restated (`3°Q 2026`, `2°Q 2025 restated`) headers, scope horizontal `Group | Domestic | International` blocks to `Group`, support vertical section re-headers, disambiguate `Total equity` vs `Shareholders' equity`, strip `1)`/`***` footnote suffixes, skip definition/disclaimer/notes/divisional/split sheets, and add EU bank aliases.
- Added atomic `FilingsStore.replace_financial_observations` in `store.py` / `worker.py` / `cli.py` so `.xlsx` re-extraction purges stale ghost periods/segment rows, and enabled databook extraction on `financial_statements` `.xlsx` filings in `worker.py`.
- Fixed bank `compute_ltm_snapshot` in `financials.py` to anchor on `operating_income`/`net_interest_income`/`net_income` and synthesize missing `6M`/`9M` YTD from standalone quarters; supported top-down totals and normalized Excel indents in `databook_statements.py` (`databook-bs-2`); merged quarterly BS trees into `bank_bs_bridge` and populated LTM bank equity bridge & `RoE`/`RoTBV` (`service.py`, `financials.py`).

### Upgrade
- Action required: none (PDF trees auto-refresh under `pdf-layout-4` and project `tier=2` observations on next sync or `filings-library backfill-statements`).
- Rollback: compatible with 0.40.1 (zero schema changes).

## [0.40.1] - 2026-12-03

### Fixed
- `filings_library/databook_extract` & `financials`: parse two-row `Q1-3`/`9M`/`Q1-2`/`6M` and `Mar`/`Jun`/`Sep`/`Dec` databook headers cleanly without falling through to bare-year `FY20xx`; skip segment-only databook sheets (`*segment*` without `group`/`consolidated`) during default mapping so divisional figures never overwrite Group totals; drop future-dated `databook_xlsx`/`pdf_layout` observations (`period_end > min(today, filed_date) + 15d`) at both extraction and read time.
- `filings_library/web_static`: trigger cached market/valuation fetch when entering the Financials tab on any sub-tab so bank (`P/TBV`, `P/BV`, `TBV`, `Div Yield`) and corporate (`EV`, `Net Debt`, `LTM EBITDA`, `EV/EBITDA`) header chips render immediately on initial load.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.40.0 (zero schema changes).

## [0.40.0] - 2026-12-03

### Added
- `filings_library/financials` & `web_static`: extend bank capital metrics and valuation bridge with `foreseeable_distributions`, `tier1_capital`, `total_capital_ratio`, `leverage_ratio`, `cet1_mda_requirement`, `tangible_book_value_ex_distributions`, `cet1_mda_headroom_bps`, and deterministic CET1/Tier 1 ratio tie-out checks (`bank_cet1_ratio_tieout`, `bank_tier1_ratio_tieout`).
- `filings_library/databook_extract`: include Capital, Regulatory, and Equity sheets alongside `Group`, add col-B label scanning, `Mon-YY` period headers, footnote-marker stripping, percentage-to-decimal ratio normalization, and mixed-scale self-calibration against `cet1_capital / rwa ≈ cet1_ratio`.
- `filings_library/llm_financials` & `cli`: wire bounded, cached Tier 3 bank capital extraction (`extract_bank_capital_for_company`) and add `filings-library backfill-capital` CLI subcommand.
- `earnings_watch/ir_harvest`: explicitly classify Pillar 3 regulatory capital disclosures and SREP / Pillar 2 (P2R) announcements.

### Upgrade
- Action required: none (run `filings-library backfill-capital` to populate bank capital rows across existing databooks/filings).
- Rollback: compatible with 0.39.1 (zero schema changes).

## [0.39.1] - 2026-12-03

### Fixed
- `filings_library/web`: sort financial period columns canonically via `sortFinancialPeriods()` across all Financials sub-tabs and periodicities (`FY + Q`, `Annual`, `Quarterly`), defaulting to `Old → New` with a clear `Old → New | New → Old` segmented toggle persisted in `localStorage`.
- `filings_library/web`: load `/market` (cached) when opening `Ratios & Valuation` so the Corporate Valuation & Leverage Bridge card always renders.
- `filings_library/web`: switch `.mkt-delta.pos/.neg` from hardcoded light-mode hex (`#15803d`/`#b91c1c`) to theme tokens (`var(--ok)`/`var(--bad)` tuned to `#4ade80`/`#f87171` in dark mode), add clear `.seg-group` / `.btn-primary` active-state styling, and increase 52-week range track/dot contrast and size.
- `filings_library/financials`: group `Diluted Share Count YoY` under `Capital Structure` so the section header is not duplicated after `Returns`.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.39.0 (zero schema changes).

## [0.39.0] - 2026-12-03

### Added
- `filings_library/financials` & `service`: add canonical canonical IFRS Bank Equity → Book Value → Tangible Book Value (TBV) [→ CET1] bridge extraction from stitched BS trees (`extract_bank_equity_bridge_from_bs_tree`, with deterministic AT1 parent-equity tie-out and Societe Generale combined tangible+intangible exclusion) plus `compute_bank_valuation()` for `P/BV`, `P/TBV`, `RoTBV`, Dividend Yield, Buyback Yield, and Total Shareholder Yield (strictly `template == "bank"`).
- `earnings_watch/connections`: attach bank `valuation` to `/api/companies/{source_key}/market`, falling back to `dividend_declarations` from filings when `yfinance` omits UK `.L` bank dividends (Barclays, NatWest) and incorporating active buyback authorizations.
- `filings_library/web_static`: render bank valuation header chips (`P/TBV`, `P/BV`, `TBV`, `Total Yield` / `Div Yield`) and the **Bank Valuation & Equity → TBV → CET1 Bridge** card on the `Ratios & Valuation` sub-tab (corporates retain EV / Net Debt / EBITDA unchanged).

### Fixed
- `earnings_watch/engine/market`: add a 340-day calendar-shift deduplication guard in `build_market_summary` so ex-dates shifting a few days earlier year-over-year (e.g., UniCredit) no longer double-count a dividend inside the 365-day TTM window.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.38.1 (zero schema changes).

## [0.38.1] - 2026-12-03

### Fixed
- `filings_library/web`: render company switches immediately on click with active-row highlight, cached header/market summary from `/api/companies`, lazy per-tab fetches (1 request instead of 5 on Filings/Financials/News), `AbortController` cancellation, 60 s bounded LRU response cache, preserved sidebar DOM/scroll and `.matrix-pane` scroll, `user-select: none` on `.company-row`, and no-op on re-clicking the already-selected company.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.38.0 (zero schema changes).

## [0.38.0] - 2026-12-03

### Added
- `filings_library/web_static`: upgrade Financials table UX with sticky line-item column + sticky header, compact analyst row density, hover-only source-filing links, chronological column order toggle (`Oldest → Newest` / `Newest → Oldest`), optional inline YoY % display, multi-series click-to-chart SVG, and a dedicated **Ratios & Valuation** sub-tab.
- `filings_library/financials` & `xbrl`: add split D&A (`Depreciation` + `AmortizationOfIntangibleAssets`), expanded financial debt (`LongTermNotesAndLoans`, `NotesPayableCurrent`, `LongTermDebtAndCapitalLeaseObligations`, `CommercialPaper`), `minority_interest`, `preferred_stock`, and operating lease memo extraction; add LTM calculation, analytical ratios/margins, and FX-safe Corporate Enterprise Value, Net Debt / Net Cash, EBITDA, EV/EBITDA, EV/Sales, EV/FCF, and Net Debt/EBITDA (strictly suppressed for bank templates).
- `earnings_watch/store/market` & `market_sync`: add daily FX pair storage (`upsert_fx_rate` / `read_fx_rate` with direct/inverse/USD-cross lookup) and attach corporate `valuation` to `/api/companies/{source_key}/market` and header chips.
- `filings_library/xlsx_export`: add `Ratios & Valuation` sheet to `.xlsx` exports.

### Fixed
- `filings_library/web_static`: surface `/api/companies/*/as-reported` fetch failures with a visible alert banner and Retry button instead of silently hiding statement sub-tabs.
- `tests/test_dividend_id_and_market_yield.py`: update mock for `eod_market_data.sources.yfinance.YFinanceSource`.

### Upgrade
- Action required: none (re-sync market data and SEC XBRL facts as needed for split D&A / FX rates).
- Rollback: compatible with 0.37.0 (zero schema changes).

## [0.37.0] - 2026-12-01

### Fixed
- `filings_library/sec_statements`: admit `MenuCategory="Uncategorized"` behind `"Statements"` in `discover_primary_statement_roles` and recognize `"Statements of (Loss) Income"` / `"Statements of Income (Loss)"` titles (Fixes #26).
- `filings_library/pdf_statements` & `statement_tieout`: support Italian bank PDF primary statements with European `DD.MM.YYYY` dotted dates, trailing `Changes / amount / %` variance-column truncation (while preserving right-aligned currency/scale headers), `a)/b)/of which:` memo exclusion from subtotal sums, and `"Statement of consolidated comprehensive income"` continuation stops (`pdf-layout-3`, Fixes #25).

### Upgrade
- Action required: none.
- Rollback: compatible with 0.36.0 (zero schema changes).

## [0.36.0] - 2026-12-01

### Added
- `filings_library/cli`: add `--force` flag to `filings-library backfill-statements` for targeted SEC/ESEF tree rebuilds (recommended with `--source-key`).
- `filings_library/sec_statements`: add same-form-type row-coverage regression warning (`sec_statements:coverage_drop_<stmt>`) when a newly extracted SEC filing drops below 50% of the prior filing's populated rows.

### Fixed
- `filings_library/sec_statements`: add case-insensitive single-member consolidated `dei:LegalEntityAxis` context fallback with highest-`decimals`-first deduplication (fixes Deutsche Bank FY2024–FY2025 `20-F` statement extraction collapse, #24).
- `filings_library/pdf_statements`: quarantine `Notes to the`, `Information on the consolidated`, `Reclassified`, and `Reconciliation between` headings (`pdf-layout-2`), resolve `FY2025`/`2025FY` fiscal labels to ISO year-end dates before extraction, and auto-delete superseded `pdf_layout` annual trees when XBRL covers the same period.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.35.1 (zero schema changes).

## [0.35.1] - 2026-12-01

### Fixed
- `filings_library/esef_statements`: recognize IFRS `Statementofcomprehensiveincomeprofitorloss` role URIs (scoring `RevenueFromInterest`, `InterestRevenueExpense`, and `IncomeStatementAbstract` while reserving the OCI penalty for pure OCI roles) and bump `ESEF_TREE_EXTRACTOR_VERSION` to `2.0.1`.
- `filings_library/cli`: run `sync_esef_statement_trees_for_company` for all LEI issuers (including dual-listed SEC + ESEF issuers) during `backfill-statements`, matching `worker.py`.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.35.0 (zero schema changes).

## [0.35.0] - 2026-12-01

### Added
- `filings_library/esef_statements` & `sec_statements`: stamp `source_method` (`esef_xbrl` / `sec_xbrl`) and explicit extractor versions (`2.0.0` / `1.1.0`) on emitted statement trees, with automatic ESEF rebuilds on version mismatch and a `force` option.
- `filings_library/cli`: add `filings-library prune-statement-trees [--apply]` (default dry-run) to list or remove superseded duplicate PDF/HTML annual trees and mis-dated PDF trees.

### Fixed
- `filings_library/esef_statements`: exclude Statement of Changes in Equity roles from P&L discovery (scoring P&L candidates on `ProfitLossBeforeTax`, `IncomeTaxExpenseContinuingOperations`, and `Revenue`) and merge split Assets-only + Equity&Liabilities-only roles into a unified Balance Sheet.
- `filings_library/statement_stitcher`: enforce coverage-based single-filing period ownership (highest-ranked filing achieving >= 80% of widest cell coverage owns each period column exclusively) and prune sparse `< 25%` ghost columns.
- `filings_library/pdf_statements`, `html_statements`, `worker`, & `cli`: protect legacy `source_method=None` XBRL trees from PDF/HTML overwrites, align worker and CLI on full-tree per-period XBRL gating, and quarantine undated or future-dated PDF statements (`period_end > filing_date + 7d`).

### Upgrade
- Action required: run `filings-library backfill-statements` to automatically rebuild ESEF trees to version `2.0.0`, and review `filings-library prune-statement-trees` (dry-run) before applying cleanup of legacy duplicate/mis-dated trees.
- Rollback: compatible with 0.34.0 (zero schema changes).

## [0.34.0] - 2026-12-01

### Added
- `filings_library`: extract shared `statement_tieout.py` engine (stack-reduction, expense-magnitude weights, signed BS identities, canonical subtotal-family normalization) used by both `pdf_statements.py` and `html_statements.py`.
- `filings_library/store`: add idempotent `append_document_warning` and record quarantine tags on `documents.extractor_warnings` when periodic PDF/HTML filings yield no verified statement tree.

### Fixed
- `filings_library/statement_stitcher`: require complete child coverage and bind calculation checks to the exact filing owning the parent subtotal (eliminating false-positive historical tie-out warnings) and fall back to sibling-statement currency units when a statement omits `unit`.
- `filings_library/sec_statements` & `esef_statements`: accept combined P&L + Other Comprehensive Income statements (ranked below pure P&L) and widen ESEF Balance Sheet detection (`200000` / `ifrs-full:EquityAndLiabilities`).
- `filings_library/databook_statements` & `cli`: guard `openpyxl` reads on `spreadsheetml` MIME and ZIP magic bytes (`PK`) so non-XLSX databook PDFs never fail backfill.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.33.0 (zero schema changes).

## [0.33.0] - 2026-12-01

### Added
- `filings_library`: add deterministic HTML/Markdown pipe-table statement extractor (`html_statements.py`) for SEC `424B4`/`S-1`/`F-1` offerings and `6-K` interim reports, supporting mixed-duration columns, `(continued)` table merging, shifted currency spacer columns, unlabeled BS subtotals, and expense-magnitude weighted tie-outs.
- `filings_library/statement_stitcher`: admit `offering` and `current_report` trees at lowest form-family priority so `sec_xbrl` supersedes automatically once a `10-K`/`10-Q`/`20-F` is filed.

### Fixed
- `filings_library/printed_numbers`: support outer currency symbols before parentheses (`$ (1,531)`), add KRW/Korean won detection, use word-boundary currency matching so `"unaudited"` cannot match `"AUD"`, and ignore `"except ... in thousands"` qualifiers when detecting monetary scale.

### Upgrade
- Action required: none (run `filings-library backfill-statements` to populate `424B4`/`6-K` statement trees immediately; worker also syncs incrementally).
- Rollback: compatible with 0.32.0 (zero schema changes).

## [0.32.0] - 2026-11-30

### Added
- `filings_library`: add deterministic native-text PDF primary financial statement extractor (`printed_numbers.py`, `pdf_statements.py`) supporting `-layout` with `-raw` fallback, explicit IFRS selection, multi-page continuations, unlabeled section subtotals, stack-reduction sums/differences, canonical subtotal-family keys, and strict tie-out gating.
- `filings_library`: add deterministic Excel databook Balance Sheet extractor (`databook_statements.py`) emitting Contract A `statement_tree.json` with indent hierarchy and disambiguated duplicate labels.
- `filings_library`: add guarded `filings-library repair-asx-html` CLI command and ASX `displayAnnouncement.do` `pdfURL` resolution with terms-gate HTML rejection.
- `filings_library`: add half-year/YTD `interim` periodicity, tree-level `form_family` gating, `source_precision` tie-out tolerance, and row-level `locator` click-through in `statement_stitcher.py` and the Financials UI.

### Fixed
- `filings_library/databook_extract`: isolate consolidated `Group` sheet from divisional segment sheets to prevent standardized metric collisions.
- `filings_library/cli`: extend `backfill-statements` to scan all issuers (including non-CIK/LEI HKEX, ASX, and databook issuers) with version-aware re-sync.

### Upgrade
- Action required: none (run `filings-library repair-asx-html` + `sync` for ASX gate-page cleanup, and `filings-library backfill-statements` to populate PDF/databook statement trees immediately; worker also syncs incrementally).
- Rollback: compatible with 0.31.0 (zero schema changes).

## [0.31.0] - 2026-11-30

### Added
- `filings_library`: add HTTP `Range` remote ZIP linkbase reader (`remote_zip.py`) and EU/UK ESEF As-Reported statement tree extractor (`esef_statements.py`) joining Range-extracted `_pre/_cal/_lab-en.xml` with cached `esef_json_cache` OIM facts.
- `filings_library`: merge multi-block `<presentationLink>`/`<calculationLink>` elements per role, add embedded `*.xsd` linkbase fallback for SEC filers without loose linkbase files (e.g. Oracle), enable `"ESEF"` annual stitching, and extend `worker.py` + `filings-library backfill-statements` to both SEC and ESEF issuers.

### Upgrade
- Action required: none (run `filings-library backfill-statements` to populate EU/UK ESEF and Oracle statement trees immediately; worker also syncs incrementally).
- Rollback: compatible with 0.30.3 (zero schema changes).

## [0.30.3] - 2026-11-30

### Fixed
- `earnings_watch/service`: mark past read-time merged dividend events with `status="past"` so historical declarations (2016–present) do not flood ICS calendar feeds, and deduplicate same-day milestones preferring declarations with a per-share amount.
- `filings_library/capital_returns`: filter out quarterly buyback execution progress updates (`repurchased and cancelled a further`, `we purchased around`, `executed approximately`) and require buyback context while skipping `remaining` / `returned to shareholders` amounts.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.30.2.

## [0.30.2] - 2026-11-30

### Fixed
- `filings_library/capital_returns`: extract fallback announcement/start dates from undated continental EU bank IR PDFs (English, Italian, DD/MM/YYYY, and `"began"`/`"launched"` window starts), prevent share-cancellation clauses from marking buyback programs `cancelled`, classify completion reports mentioning prior launch dates as `completed`, support Italian `programma di acquisto di azioni proprie` / `miliardi` amounts, and group adjacent paragraphs so multi-tranche results releases emit separate events.
- `email`: add muted class to email section headings for dark-mode contrast.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.30.1.

## [0.30.1] - 2026-11-30

### Fixed
- `filings_library/capital_returns`: prevent regex backtracking on scaled total dividend amounts (e.g. `£955 million or 12.0 pence per ordinary share` now extracts `0.12 GBP`), capture `"will pay ... dividend ... on <date>"` payment dates, skip preferred-stock-only dividend clauses, and skip historical remaining-authorization buyback status paragraphs.
- `earnings_watch/market_sync`: refresh US `market_upcoming_dividends` once per UTC day even when EOD price bars are already fresh.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.30.0.

## [0.30.0] - 2026-11-30

### Added
- `filings_library`: add SEC XBRL linkbase (`FilingSummary.xml`, `_pre.xml`, `_cal.xml`, `_lab.xml`) + streaming `_htm.xml` As-Reported primary statement extractor (`sec_statements.py`), additive `filing_statement_trees` table, incremental worker sync, and `filings-library backfill-statements` CLI.
- `filings_library`: add multi-period As-Reported statement stitcher with `_cal.xml` subtotal tie-out checks, quarterly Cash Flow YTD vs. standalone modes, `% of Revenue` and `YoY %` ratios, `/api/companies/{source_key}/as-reported` (+ `.xlsx` multi-tab export), and Financials UI sub-tabs (`Income Statement | Balance Sheet | Cash Flow | Standardized`).

### Upgrade
- Action required: none (run `filings-library backfill-statements` to populate historical SEC statement trees immediately; worker also syncs incrementally).
- Rollback: compatible with 0.29.2 (additive `CREATE TABLE IF NOT EXISTS filing_statement_trees` only).

## [0.29.2] - 2026-11-30

### Fixed
- `filings_library/capital_returns`: exclude daily share-cancellation notices past Form 6-K cover boilerplate, require concrete program attributes before emitting buyback events, require dividend/per-share context on extracted dividend amounts, and reject implausibly far-future (>400d) deal/debt dates.
- `filings_library/cli`: add `--rebuild` flag to `filings-library backfill-capital-returns` to clear stale extracted rows before re-running.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.29.1.

## [0.29.1] - 2026-11-30

### Fixed
- `filings_library`: wire `doc_id_by_accn` in SEC worker persistence, link ESEF observations to matching annual report documents, prefer linked `document_id` on observation tie-breaks, and pass `data-jump-locator` when opening source filings from financials tables.
- `filings_library`: prevent trailing-12-month (`12M`) flow disclosures in `10-Q`/`10-Q/A` filings from being coerced into `FY` or fabricating bogus `Q4` periods.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.29.0 (zero schema changes).

## [0.29.0] - 2026-11-30

### Added
- `market`: compute `ttm_dividend` and `ttm_yield_pct` in `build_market_summary` and persist US-only `yfinance` upcoming dividend dates in `market_upcoming_dividends`.
- `filings_library`: add deterministic ingest extraction and additive tables (`dividend_declarations` and append-only `buyback_events`), `filings-library backfill-capital-returns` CLI, and scoped `FilingsService` read APIs.
- `service` / `connections` / `mcp` / UI: merge dividend declarations and US market secondary hints at read time into `upcoming`, ICS (behind `dividend_calendar_mode`), and `earnings_company_brief`, plus Yield chip, Active Buyback pill, `/api/companies/{source_key}/capital-returns`, and Capital Returns UI tables.

### Fixed
- `model/sources`: stop collapsing quarterly dividend slugs onto `{year}-dividend` (fallback to `{year}-{month:02d}`) and distinguish unqualified vs `ex`/`record`/`pay` milestones in `same_day_dedupe_key`.

### Upgrade
- Action required: none (optional one-shot `filings-library backfill-capital-returns` populates historical stored filings).
- Rollback: compatible with 0.28.3 (all new SQLite tables are additive `CREATE TABLE IF NOT EXISTS`; `earnings.sqlite3` stays `SCHEMA = 3`).

## [0.28.3] - 2026-11-30

### Fixed
- `market`: resolve US equity market identity when an explicit US exchange MIC (`XNAS`, `XNYS`, `ARCX`, `XASE`, `BATS`) and SEC CIK are present even without an ISIN, while keeping bond `XS` ISINs unmapped.
- `sec_edgar`: ingest SEC `424B4` final IPO prospectuses under `offering` with readable `424B4 · Final Prospectus` titles (skipping redundant `S-1`/`S-1/A`/`F-1`/`F-1/A` drafts).
- `filings`: gate `has_company_facts` and `earnings_company_brief.financials.has_facts` on actual financial facts (`us-gaap`/`ifrs-full` or extracted observations) so `ffd`-only SEC companyfacts blobs on newly IPO'd issuers do not show a false `XBRL` badge.
- `filings_library` web UI: surface `/api/documents` load failures in `selectCompany()` with an explicit error message and Retry button instead of silently rendering a misleading `All (0)` / `Showing 0 of N filings` empty state and poisoning `companyDocsSourceKey`.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.28.2.

## [0.28.2] - 2026-11-30

### Fixed
- `gap_hunt`: merge multiple captures sharing the same SPA URL in `_load_captures()` (unioning verified links and appending distinct text within budget) so paginated or year-tabbed captures no longer overwrite each other.
- `research_server`: prioritize official document (`.pdf`/`.xlsx`/`.pptx`/`.csv`) and IR-archive links ahead of navigation chrome before slicing `open_page` links to 100, and validate optional bounded `actions` (up to 4 steps, 160 chars each) for client-side archive traversal.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.28.1.

## [0.28.1] - 2026-11-30

### Fixed
- Pass `--extra filings` to `uv run` in `make rollback-check` so isolated detached-worktree rollback verification installs the `filings` extra required by `tests/test_unified_filings.py`.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.28.0 and 0.27.1.

## [0.28.0] - 2026-11-30

### Added
- `filings_statements`: added `cost_of_revenue`, `research_and_development`, and `diluted_shares` standardized XBRL lines, plus a `derived_rows` section with exact, sign-safe analyst metrics (`gross_profit_derived` fallback when `GrossProfit` is untagged, `gross_margin_pct`, `operating_margin_pct`, `net_margin_pct`, `free_cash_flow`, `revenue_yoy_pct`, `net_income_yoy_pct`).
- `filings_facts`: added friendly standardized metric alias resolution (e.g., `revenue`, `capex`, `cash`, `diluted_shares`) and optional `concept_search` discovery mode returning available XBRL concept names, labels, units, and entry counts.
- `filings_outline`: added `phrase_hits` (exact multi-word phrase count) and `table_count` (markdown table count per chunk) to pinpoint financial statements inside large non-US ESEF and PDF filings.
- Optional worker-only `earnings-watch[market]` extra backed by `eod-market-data` and a public-only `/data/market.sqlite3` store (keeping the read-only `serve` image pandas-free and zero-egress), plus `Source.market_symbol` / `Source.market_exchange`, `earnings-watch market-sync`, pure `engine/market.py` (`GBp`/`GBX` ÷ 100 normalization on close & market cap, split/dividend-adjusted returns, 52W range, BMO/AMC earnings reactions), `GET /api/companies/{source_key}/market`, `earnings_market_data` MCP tool, `earnings_company_brief` market section, dossier Market Header Strip, collapsible inline SVG chart with `E`/`D`/`S` markers, and Events reaction table.
- Daily earnings brief (`notify.py`, `render.py`): on Mondays when `weekly_brief` is disabled, expand the upcoming events lookahead from 48h to 7 days (`lookahead_days: 7`) while keeping documents and calendar changes scoped to the 24h delta.
- Multi-tier historical financials ledger (`financial_observations`, `financial_mappings`, `esef_json_cache`, preserving `SCHEMA_VERSION == 1`) plus persisted `extractor_warnings` on `documents`: Tier 1 SEC (`fiscal-q` period fix, YTD→Q2/Q3 cash flows, `FY-9M=Q4`, `S-1`/`F-1`, `PaymentsToAcquireProductiveAssets`) + Tier 1 ESEF OIM `xBRL-JSON` (`filings.xbrl.org` rate-limited per-`fxo_id` cache, `-1 day` exclusive instant fix, Bank IFRS metrics) + Tier 2 declarative `.xlsx` databook extractor (`openpyxl` merged-header forward-fill) + Tier 3 bounded PDF/KPI literal-occurrence validator + upgraded `/filings` `FY + Q` Financials tab (Corporate vs Bank templates omitting Bank Cash Flow by default), 3-tab `.xlsx` download (`GET /api/companies/{source_key}/financials.xlsx`), and `combined` periodicity in `filings_statements` MCP.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.27.1.

## [0.27.1] - 2026-11-30

### Fixed
- Self-heal poisoned `ir_seen_urls` by decoupling deterministic HTML IR harvesting from `ir_seen_urls` (deduplicating against `ir_assets`) and guarding dedicated doc hubs against poisoning document URLs on empty LLM chunks.
- Broaden anchor-only deterministic IR harvesting to direct PDF/XLSX/PPTX/CSV reports with hyphen/underscore normalization, `financial_statements` and `results announcement` classification, and `DD-MM-YYYY` / `3Q26` / `9M26` date/period inference.
- Propagate icon-only card links out of short metadata `<div>` wrappers so sibling card headings (`<h2>`) reach manifest context, and follow up to 3 same-apex IR section sub-hubs linked under `archive_url`.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.27.0.

## [0.27.0] - 2026-11-30

### Changed
- Upgraded all 9 `filings_*` MCP tools to fleet standards: read-only annotations, explicit titles, documented parameters, `Literal` enums, lean schemas middleware, server `instructions` with untrusted-content rule, `mask_error_details=True`, closed JSON error envelopes, and `MAX_RESPONSE` guard.
- Hardened `earnings_*` MCP server with `mask_error_details=True`, `json_response=True`, untrusted-content + cross-tool server `instructions`, and `retryable`/`action`/`next_step` MCP error envelopes.

### Added
- `earnings_recent` MCP tool exposing recently past earnings milestones with result-document links.
- `company_analysis` MCP prompt guiding end-to-end company analysis across `earnings_*`, `filings_*`, and archived news articles.
- `earnings_company_brief` optional `include`, `periodicity`, and `response_format` (`concise`/`detailed`) parameters, plus `period_coverage` summary, `transcript_origin`, `source_url`, and explicit `filings_read_failed` error reporting.
- `filings_status` optional `detail` (`summary` default / `full`) and `source_key` parameters to prevent inline response overflow on large portfolios.
- `filings_diff` section-level change overview when `locator` is omitted and optional `format="markdown"` compact redline output.
- `filings_list_documents` optional `form_families` filter plus enriched `display_form_type`, `transcript_origin`, `webcast_vendor`, and `viewer_url` fields.
- Golden MCP surface snapshot `tests/filings/surface.json` with schema/annotation/size-budget checks.
- Add an `Annual | Quarterly` periodicity toggle to the Company Financials tab in the Web UI.

### Fixed
- Backfill missing SEC periodic XBRL filings (`10-K`/`20-F`/`40-F`/`10-Q` and `/A`) from per-filing `*_htm.xml` instances when SEC EDGAR `companyfacts` lags behind indexed filings (including IFRS `20-F` issuers such as Nu Holdings and Prenetics), using taxonomy-scoped (`us-gaap`/`ifrs-full`) accession gap detection, streaming XML parsing, `dei` fiscal year/period metadata, precision-aware deduplication, Regulation S-X Rule 3-09/3-05/3-14 amendment guards, and per-accession CAS caching.
- Select the dominant reporting unit per metric in `build_xbrl_statements` instead of locking to the first-seen alphabetical unit key under `sort_keys=True`.
- Map `ifrs-full:RevenueFromContractsWithCustomers` to standardized Revenue in `STANDARD_XBRL_METRICS` and include `40-F`/`40-F/A` in SEC EDGAR form discovery.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.26.4.

## [0.26.4] - 2026-11-30

### Fixed
- Prevent `audio_transcribe` queue starvation when recent webcasts return `WebcastNotReadyError`, `WebcastCaptchaRequiredError`, or `WebcastAccessDeniedError` by recording completion notes, enforcing a cooldown before re-enqueueing recent terminal jobs, and excluding fast skips from the per-sync transcription budget.
- Check Media-Server `init_resp["errors"]` (including `code 1011 / player.error.access_denied`) before submitting a guestbook form so denied players fail cleanly instead of triggering misleading `code 1007` session errors.
- Allow optional `/lan/<lang>` path suffixes on `edge.media-server.com/mmc/p/<hash>` URLs in the Media-Server webcast resolver.
- Route all direct audio URLs (e.g. `.mp3` prepared remarks) to `audio_transcribe` instead of falling through to the document text extractor (`415 Unsupported Media Type`).

### Upgrade
- Action required: none.
- Rollback: compatible with 0.26.3.

## [0.26.3] - 2026-11-30

### Changed
- Reorder primary navigation tabs to `Companies` first, `Calendar` second (`Companies | Calendar`), and redirect bare `/` to `/filings` when the unified Companies/Filings workspace is enabled.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.26.2.

## [0.26.2] - 2026-11-29

### Changed
- Streamline primary segmented navigation to `Calendar` and `Companies`, and move `/?view=companies` to a topbar `Manage` utility link (plus a compact `Manage` link in the Companies left-rail header).
- Redesign `Tracked companies` (`/?view=companies`) to match `Calendar` and `Companies`: move `+ Add company` (unified popover with `<datalist>` autocomplete, visible `Exchange`, and collapsible discovery hints) and `Import CSV` into the page header, replace `<select>` with live-counted `.filter-pills`, and use compact CSS Grid rows (`Company | Next event | Alerts`) omitting redundant `Holding` pills.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.26.1.

## [0.26.1] - 2026-11-29

### Fixed
- Prevent `.matrix-pane` flex-column shrinking from vertically clipping `.dossier-tabs` (`Filings | Financials | Events | News`) and wide tables in the Companies dossier by setting `min-width: 0` on `.matrix-pane`, `flex-shrink: 0` on `.matrix-pane > *`, and `flex: 0 0 auto; flex-wrap: wrap` on `.dossier-tabs`.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.26.0.

## [0.26.0] - 2026-11-29

### Changed
- Unify top-level navigation to 3 tabs (`Calendar`, `Companies`, `Portfolio`) and keep `/?view=calendar` as an unlisted working route.
- Redesign the `Calendar` view into compact, scannable agenda rows and replace company section filter pills with underline tabs (`Filings`, `Financials`, `Events`, `News`).
- Update `Portfolio` (`Holdings & Watchlist`) to use `Alerts: On/Off` toggles and move IR asset links into the company dossier.

### Added
- Enrich `/api/companies` on the unified mount with all tracked issuers (including companies with 0 indexed filings), `is_holding`/`is_watchlist` flags, and `next_event` so every company link opens a working dossier.
- Add week-and-month calendar grouping (`group_upcoming_calendar`), orthogonal Scope/Type filters, a clickable Month overview grid, and an in-header `Subscribe (.ics)` popover on the `Calendar` view.
- Add mobile master-detail company picker (`← All N companies`) and Issuer IR Resources section inside the company `Events` tab.

### Fixed
- Fix `company_brief_calendar()` to emit actual event timing, certainty, source URLs, and document links instead of dropping them to `All-day`.
- Format browser local timezones with `Intl.DateTimeFormat` `timeZoneName: "short"` (`GMT+8` instead of `Etc/GMT-8`), pass `omit_iso_date=True` on Conference summaries, and format adapter labels in the company dossier header.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.25.1.

## [0.25.1] - 2026-11-29

### Fixed
- Wire bounded `normalize_unmatched_filings_metadata` into `Maintenance.sweep()` before `hunt_overdue_filing_gaps`, and read/compact up to 3 leading sections (collapsing `pdftotext -layout` whitespace) so cover-page padding no longer truncates fiscal period-end text.
- Set `max_turns=10` on `hunt_overdue_filing_gaps` research tasks and instruct `open_page` to retry with `render=true` on JS-rendered IR archives.
- Run `arm64` GitHub Actions image qualification and release builds natively on `ubuntu-24.04-arm` without QEMU.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.25.0.

## [0.25.0] - 2026-11-29

### Added
- Add shared IR title normalization (`is_generic_ir_title`, `normalize_ir_title`, `is_sec_periodic_ir_mirror`) in `earnings_watch.model.documents` and use it across Q4/deterministic IR harvesting and `EarningsWatchAdapter`.
- Add metadata-only reconciliation (`FilingsStore.update_document_metadata`) in `filings_library.worker` so existing rows pick up corrected titles, dates, periods, and form families on subsequent syncs instead of staying frozen.
- Add table-aware SEC 8-K item heading splitting in `html_ixbrl.py` and two-tier SEC title synthesis (canonical 8-K item labels and `period_end` on periodic filings at discovery, plus post-extraction headline enrichment for Item 8.01/7.01 and EX-99.1).
- Add one-shot named migration tracking in `schema_meta` (`v2_metadata_cleanup`) while keeping `SCHEMA_VERSION = 1`.
- Add canonical accounting-period reconciliation (`filings_library.periods`): rolling 2 completed fiscal years + YTD expected-period ledger (`FY`, `Q1`-`Q3`, `H1`) with 52/53-week fiscal-calendar handling, exposed in `filings_status` (`period_coverage`, `total_overdue_periods`, `companies_with_overdue_periods`) and the Filings Web UI.
- Add additive `documents.fiscal_period`, `companies.fy_end_month`, and `companies.period_scheme` columns in `filings.sqlite3` with idempotent migration, automatic recomputation when a company's fiscal calendar changes, and preservation of repaired `filing_date`/`fiscal_period` on re-upsert.
- Add `coverage_verdicts` table in `earnings.db` and bounded agentic metadata normalizer (`normalize_unmatched_filings_metadata`) + overdue-filings gap hunter (`hunt_overdue_filing_gaps`, CLI `earnings-watch gap-hunt`, and end-of-sweep hook) with capture-file corroboration.

- Add `company_news_links` storage (with self-healing v3 table creation and URL-normalized deduplication) and `POST /internal/news-links` bearer-authenticated batch ingestion endpoint (plus `source_key` on `GET /internal/targets`) for verified corporate news attribution.
- Separate verified Company News and headline matches from body-only passing Archive Mentions in `/api/companies/{source_key}/news`, `earnings_company_brief`, and the Filings WebUI (`Company News` + collapsed `Mentioned in` drawer).
- Classify material non-earnings corporate announcements on `announcements_url` as `current_report` in `ir_harvest` (with word-boundary matching and LLM-exclusion guard) so non-SEC issuers populate Regulatory & IR Announcements.

### Fixed
- Upgrade `signin-window[oidc]` to `>=0.17.1,<0.18` for 12-hour browser sessions and OIDC Back-Channel Logout (`/connections/backchannel-logout`).
- Skip future Q4 `GetEventList` items (`> ref_date`) and future `FormFamily.WEBCAST` candidates, treat Q4 `ReportDate` on `10-K`/`10-Q`/`20-F` rows as `period` rather than `published_date`, and skip redundant IR `10-K`/`10-Q`/`20-F` mirrors when `sec_cik` is set so `filings_diff` compares canonical periodic reports.
- Adopt resolved webcast titles over generic placeholders (`Listen to webcast`) during ASR transcription and supersede duplicate `webcast_replay` stubs once transcribed.
- Default MCP `filings_list_documents` to exclude `webcast` rows when `form_family` is omitted and exclude `webcast` rows from `FilingsService.status()` `latest_filing_date`.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.24.4; `SCHEMA_VERSION` remains 1 and `v2_metadata_cleanup` is an idempotent data-only backfill.

## [0.24.4] - 2026-11-29

### Fixed
- Read Media-Server guestbook dropdown choices from `multiValues` (in addition to `value_parameters`) in `filings_library.webcast._resolve_media_server()`, preferring `"Individual investor"` or `"Other"` option IDs over free-text fallbacks to fix `code 1021 VALUE_NOT_ALLOWED` rejections on issuers with mandatory custom dropdown fields.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.24.3.

## [0.24.3] - 2026-11-29

### Fixed

- Upgrade `signin-window[oidc]` to `>=0.16.1,<0.17` to store bounded per-state pending OIDC login attempts without clobbering overlapping logins and log static callback rejection reasons.
- Deduplicate concurrent `401` redirects to `/connections/login` in the Filings WebUI (`app.js`) so simultaneous API calls on an expired browser session trigger only one sign-in navigation.

### Upgrade

- Action required: None.
- Rollback: compatible with `v0.24.2`.

## [0.24.2] - 2026-11-29

### Fixed

- Unlock natural full-page vertical scrolling and horizontal table scrolling on mobile (`<= 860px`) in the Filings workspace (`app.css`) so company tables (Calendar, Filings, Corporate News) and the Document Reader are no longer clipped below the company list pane.

### Upgrade

- Action required: none.
- Rollback: compatible with 0.24.1; SQLite schemas and existing configuration remain unchanged.

## [0.24.1] - 2026-11-29

### Fixed
- Fall back to `certifi.where()` in `test_build_aia_ssl_context_loads_valid_pem_intermediate_and_keeps_verify` when uv-managed standalone Python has an empty default OpenSSL CA store on release runners.
- Add deterministic top-level HTML transcript, prepared-remarks, direct audio, and allowlisted webcast harvesting in `harvest_ir_assets()` (with `max_links=500`, anchor-only classification to avoid sibling-row false positives, and URL/filename date inference) so non-Q4 IR pages harvest official transcripts and call audio without requiring an LLM runner.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.24.0; SQLite schemas and existing configuration remain unchanged.

## [0.24.0] - 2026-11-29

### Added
- Add `filings_outline`, `filings_statements` (annual and quarterly standardized US-GAAP/IFRS XBRL tables), and `filings_diff` (word-level YoY/QoQ section redline) MCP tools.
- Unify virtual `#pN` chunking and pagination cursors (`next_locator`, `prev_locator`, `next_char_offset`, `total_sections`, `remaining_chars`) across `filings_read` and the Web UI.
- Upgrade `earnings_company_brief` with pillar-grouped `latest_by_family` documents, cleaned `display_form_type`, `viewer_url`, and a standardized XBRL annual `financials` snapshot.
- Upgrade `filings_facts` (`periods`, `forms`, per-concept `limit_per_company`) and `filings_search` (`form_families`, `language`, ticker resolution, transcript/financial_statements weights, enriched citations).
- Unify the Earnings Watch and embedded Filings WebUI under one server-templated top bar (`Upcoming`, `Filings`, `Watchlist`, `Calendar`) and link company names on Upcoming and Watchlist directly to `/filings?company=<key>`.
- Add optional `exclude_family` query filtering on `GET /api/documents`, a cross-company `Latest` feed at `/filings` (excluding webcasts), dynamic per-company form-family pills with counts covering all 14 families, and an in-company `Financials (XBRL)` tab.
- Upgrade the contextual Document Viewer (`/d/<doc_id>`) with a sticky breadcrumb and inline filing switcher, PDF-first default view, lazy collapsible YoY Redline / XBRL Audit inspector drawer (accessible below 1080px), cross-section search-hit stepper, and previous/next section controls.

### Fixed
- Recover missing TLS intermediate CA certificates via SSRF-safe RFC 5280 AIA `CA Issuers` chasing in `filings_library` downloads (`tls_aia.py`) when an origin serves an incomplete chain, while keeping full system-root and hostname verification enabled.
- Fix `latest_filing_date` returning `"undated"` when dated filings exist (`service.status`).
- Fix ESEF revision parser regex to accept both hyphen and slash delimiters and add idempotent startup migrations for legacy HKEX HTML `form_type`, mislabeled ESEF language, and duplicate ESEF revision supersession chaining.
- Add missing form families (`presentation`, `transcript`, `databook`, `webcast`, `circular`, `offering`) to Web UI filters, fix `.pptx`/`.xlsx` raw viewer downloads, fix `_api_company_facts` `limit=200` accession lookup truncation, and add 24h TTL skipping redundant SEC `companyfacts` re-downloads.
- Remove the dead-end top-level `Reader` and `XBRL Compare` tabs, fix the `/d/<doc_id>` `SPA_BASE` routing collision via server-templated `data-spa-base`, skip untitled SEC cover-page sections on open, open webcast rows externally instead of entering the Reader, render `####`–`######` headings, ordered lists, and validated HTTPS links in Markdown while stripping `<!-- page: N -->` comments and duplicate leading headings, and show explicit out-of-scope company notices.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.23.0; SQLite schemas and existing configuration remain unchanged.

## [0.23.0] - 2026-11-29

### Added
- Add optional read-only `news_archive_path` setting (`[paths]` / `EARNINGS_WATCH_NEWS_ARCHIVE_PATH`) to query a shared SQLite news archive for company articles with company name/alias and case-sensitive ticker matching.
- Show matched archived news articles and an inline Markdown reader in the Filings workspace Corporate News tab (`GET /api/companies/{source_key}/news`, `GET /api/news-article`) and include compact article summaries in `earnings_company_brief`.

### Fixed
- Unwrap one hop of `#EXT-X-STREAM-INF` HLS master playlists in `_try_stage_single_file_byterange_hls` by selecting the lowest-bandwidth same-host HTTPS variant before staging the single-file `#EXT-X-BYTERANGE` `.key` and `.ts`, preventing `ffmpeg` from downloading 720p HD video over 800+ sequential HTTPS range requests and timing out on video-backed Media-Server webcasts.

### Upgrade
- Action required: none (`news_archive_path` defaults to unset/off).
- Rollback: compatible with 0.22.3; SQLite schemas and existing configuration remain unchanged.

## [0.22.3] - 2026-11-29

### Fixed
- Stage single-file `#EXT-X-BYTERANGE` HLS audio playlists (`.key` + `.ts`) locally in a single HTTPS GET before running `ffmpeg -protocol_whitelist file,crypto -allowed_extensions m3u8,key,ts`, cutting 1-hour Media-Server webcast normalization from >600s timeouts (900+ sequential HTTPS range RTTs) to ~15s while keeping strict same-host public-URL validation.
- Use a browser User-Agent on the first 2-hop IR event-detail fetch to avoid unnecessary 429 breaker trips.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.22.2.

## [0.22.2] - 2026-11-29

### Fixed

- Retry 2-hop IR detail and announcement fetches with a browser User-Agent on HTTP `403`/`429` before browser fallback.
- Preserve `cap.links` from `browser.read()` fallback in the 2-hop IR harvest crawl so PDF links rendered by SPAs are extracted.

### Upgrade

- Action required: None.
- Rollback: Compatible with `v0.22.1`; no schema or configuration changes.

## [0.22.1] - 2026-11-29

### Fixed

- Extend IR asset 2-hop harvesting to resolve direct PDFs from official same-apex announcement wrapper pages (e.g. `/announcements/<slug>`) and pre-cache financial/report/presentation IR assets.
- Widen `filings_library` worker and `/internal/ir-assets/{id}/download` fallback from HTTP `403` to `403`/`429` and TLS/connection errors (`ConnectError`/`SSLError`).

### Upgrade

- Action required: None.
- Rollback: Compatible with `v0.22.0`; no schema or configuration changes.

## [0.22.0] - 2026-11-29

### Fixed
- Probe Q4 `Event.svc/GetEventList` before `Presentation.svc/GetPresentationList` in `discover_q4_ir_assets` and pass `trip_breaker_on_403=False` so `Presentation.svc` HTTP 403 responses do not poison the host-wide circuit breaker and block official transcript PDFs, direct call audio, and webcast links on Q4-hosted IR sites.
- Prioritize newest `audio_transcribe` jobs (`filing_date DESC`) in `FilingsStore.lease_job` so current-year earnings calls transcribe ahead of older historical audio backlogs.
- Handle `BrokenPipeError` when the remote Parakeet worker closes stdin early and exits with code 75 (`EX_TEMPFAIL`), raising `TranscriptionBusyError` so overlapping syncs re-queue cleanly without burning retry attempts.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.21.1.

## [0.21.1] - 2026-11-29

### Fixed
- Require positive financial/results signals in `classify_6k_family()` so routine SEC `6-K` filings (e.g., bare `6-K`, dividend declarations, redemption notices, final terms, registration statements) classify as `current_report` instead of `results_release`, with idempotent SQLite startup reclassification.
- Reject bogus future `filing_date` values (`> today + 2 days`) in `EarningsWatchAdapter` and `worker.py` (with idempotent SQLite startup repair), and sort `undated` rows after dated filings while excluding them from `since=` filters.
- Evict oldest `current_report` documents when an issuer is at `per_issuer_max_docs` so routine `6-K`/`8-K` volume never starves incoming annual, interim, results, or transcript filings.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.21.0.

## [0.21.0] - 2026-11-29

### Added
- Pure-HTTP allowlisted webcast audio resolvers for `edge.media-server.com` and `events.q4inc.com` (`filings_library.webcast`), with strict `https,tls,tcp,crypto` `ffmpeg` streaming normalization and CAPTCHA/Altcha refusal.
- Parakeet busy exit code `75` (`EX_TEMPFAIL`) handling in `filings_library.transcribe` and `worker.py` so busy responses re-queue without burning job retry attempts.
- Optional MSO ghost table and `BRIEFS_FOOTER` slot in email renderer.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.20.0.

## [0.20.0] - 2026-11-29

### Added
- Split `prepared_remarks` from full `transcript` in `ir_harvest.py` and `filings_library` so Prepared Remarks PDFs never suppress full-call Q&A ASR transcription.
- Broaden 2-hop official event-detail URL matching to include `/detail/` paths (e.g. IR calendar detail pages) and add `harvest-ir --backfill-events` for bounded historical event-detail backfills.

### Fixed
- Add UID `1001` (`appuser`) to the `filings` Docker image stage so OpenSSH remote Parakeet transcription succeeds when containers run as `1001:1001`.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.19.1.

## [0.19.1] - 2026-11-29

### Fixed
- Pin Python 3.12 in `.github/workflows/release.yml` `test` job so `uv sync --extra filings --extra extractor` uses prebuilt binary wheels instead of compiling `lxml` from source on Python 3.14.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.19.0 and 0.18.0.

## [0.19.0] - 2026-11-29

### Added
- Fold `filings_library` into `earnings-watch` as a sibling package behind optional `[filings]` and `[filings,extractor]` extras, keeping the base PyPI stdio install lightweight while adding the `earnings-watch-filings` Docker image target and `filings-library` CLI entrypoint.
- Add `FilingsStore.open_readonly()` (`mode=ro`, `query_only=ON`, strict `user_version` check) and `ContentAddressedStore(..., readonly=True)` for safe dual-DB serving alongside `earnings.db`.
- Add directory-backed `InProcessScopeResolver`, strict per-path MCP bearer auth (`/mcp`, `/monitor/mcp`, `/filings/mcp`) with duplicate-header rejection, download-only `/api/documents/{id}/raw` HTML isolation on the write origin, `/api/companies/{source_key}/{calendar,news}`, 3-tab per-company workspace UI (Corporate Calendar · Filings · Corporate News v0), and additive `earnings_company_brief` MCP tool.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.18.0.

## [0.18.0] - 2026-11-29

### Added
- Curate daily and weekly brief calendar changes: coalesce duplicate revisions per event, filter out past events and non-material metadata refreshes (preserving `notify_seq` advancement), attach previous timing for `old → new` diffs, prioritize holdings, and skip quiet days with only routine refreshes.
- Extract pure-stdlib event-label humanization into `earnings_watch.labels` (shared by `render.py` and `presentation.py`) to format `cmd`, `egm`, dividend date qualifiers, underscore document roles, and status labels cleanly.
- Redesign standalone brief and alert emails in `render.py` with inline Outlook-safe table layout, light/dark theme support, hidden inbox preheader, summary bar, semantic pills, company names, and HTTPS-only footer links.

### Fixed
- Strip revoked `holding` tags, `suppressed_updates_count`/`omitted_changes_count`, and holding-priority sort order in `outbox._eligible()` when portfolio entitlement is removed before delivery.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.17.0.

## [0.17.0] - 2026-11-29

### Added
- Always include `calendar_url` (when not an exchange portal) in `harvest_ir_assets()` so events and webcast pages are harvested alongside results hubs.
- Add bounded 2-hop crawling on official same-apex event-detail pages with a `T-1..T+14` post-call re-check window to capture official transcript PDFs, inline HTML transcripts, and media links posted after earnings calls.
- Pre-cache fetched official event-detail HTML and newly discovered `transcript` assets in `ir_asset_cache` during worker harvest so `/internal/ir-assets/{asset_id}/download` serves cached assets without WAF 502s.
- Surface verified `ir_assets` (transcripts, decks, webcasts, databooks) directly on the Companies tab in `connections.py`.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.16.2.

## [0.16.2] - 2026-11-29

### Fixed
- Compare canonicalized UTC instants in `notify.timing_signature()` instead of raw `release_tz` strings so timezone aliases (such as `EST` vs `America/New_York`) or equivalent cross-timezone clocks in `event_revisions` do not trigger false-positive urgent timing-change emails.
- Canonicalize legacy timezone abbreviations in `notify.notices()` and `render._format_event_time()` before constructing `ZoneInfo`.
- Compare `clock_key()` for same-date updates in `engine.reconcile()` so equivalent same-instant clocks are not recorded as `retimed`.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.16.1.

## [0.16.1] - 2026-11-29

### Fixed
- Filter `BRANCH` and `FUND` entities and non-`ISSUED` registrations in `providers/gleif.py` and prefer a unique active exact core-name match after stripping standard corporate legal suffixes.
- Align `discover_ir_hubs()` prompt fields (`page` and `{url, text, context}` link entries) with prompt sanitizers, include same-apex navigation links in the hub-discovery prompt while preserving strict main-content corroboration for external URLs, and fall back to `browser.read()` on `httpx` transport errors.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.16.0.

## [0.16.0] - 2026-11-28

### Added
- Add deterministic GLEIF LEI resolution (`providers/gleif.py`) and extended SEC CIK resolution from verified SEC EDGAR URLs and name matching during maintenance sweeps.
- Add corroborated IR hub site-mapper (`discover_ir_hubs`) with Q4 JSON feed probing, pre-corroboration domain blocklists, and exact main-content URL corroboration.
- Add ID-keyed internal IR asset download endpoint (`GET /internal/ir-assets/{asset_id}/download`) backed by a bounded disk blob cache (`/data/ir_asset_cache`) and shared SSRF-safe `Transport` fallback.
- Add `artifact_coverage()` ledger in `engine/coverage.py` and `FinancialReport.svc` harvesting in `discover_q4_ir_assets()`.

### Fixed
- Raise HKEXnews lookback window to 420 days, widen annual (`Q4`/`FQ4`/`H2`) cadence anchor tolerance to 75 days, prioritize future/current `.ics` links (`_MAX_ICS_LINKS=20`), and separate Fixed Income calls from Analyst earnings calls.
- Canonicalize event timezones (`GMT` -> `UTC`, `BST` -> `Europe/London`, US/EU abbreviations), deduplicate UTC-equivalent `timing_disputes`, freeze past event dates, clear stale `timing_issue` flags, and deduplicate dividend/CMD/conference events.
- Persist `ir_seen_urls` only after successful classification in bounded chunks, support empty-anchor IR asset links, include discovered hub hosts in `issuer_hosts` during the same sweep, and exclude streaming embeds (`youtube.com`, `vimeo.com`, `.m3u8`) from direct media URLs.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.15.1.

## [0.15.1] - 2026-11-28

### Fixed
- Accept optional `pref_override` on `outbox.deliver()` so external preference control planes (such as Signal Briefs) are honored during outbox dispatch instead of being suppressed by legacy `profiles.settings` defaults.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.15.0.

## [0.15.0] - 2026-11-28

### Added
- Add a one-click **Add to Outlook** button on the Calendar tab that opens Outlook on the web for work or school accounts (`outlook.office.com/calendar/0/addfromweb`) with the private feed link and the `Earnings Watch` name filled in. It is the primary action on Windows and sits beside the `webcal://` button elsewhere; the copyable link remains. Personal Outlook.com accounts are not targeted.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.14.1.

## [0.14.1] - 2026-11-28

### Fixed
- Run 2-phase `harvest_ir_assets()` during daily `sweep()` (preserving `ir_seen_urls` across `fetch_state` updates so unchanged pages make 0 LLM calls) and add `earnings-watch harvest-ir` CLI backfill command.
- Tolerate missing `ir_assets` table in `LibraryReader.ir_assets()` before `init` runs.

### Upgrade
- Action required: none.
- Rollback: compatible with 0.14.0.

## [0.14.0] - 2026-11-28

### Added
- Persist typed IR subpage URLs (`presentations_url`, `transcripts_url`, `archive_url`), `render_mode`, and `ir_platform` on `Source`.
- Add additive `ir_assets` SQLite table (idempotently created on schema v3) for non-event IR presentations, transcripts, audio replays, and webcast links.
- Add 2-phase IR asset harvester (`ir_harvest.py`) with chrome-stripping Link-Manifest delta diffing, Q4 `Presentation.svc` / `Event.svc` feeds, and 1-shot structured JSON classification.
- Decouple post-call IR asset harvesting from `released_at` in `polling.py` and pass `apex_domains` in `documents.py`.
- Emit `ir_urls.{presentations,transcripts,archive}` and `ir_assets` in `/internal/library-targets?schema=2` (v1 remains backward compatible).

### Upgrade
- Action required: none; `ir_assets` table is created automatically on startup.
- Rollback: compatible with 0.13.0.

## [0.13.0] - 2026-11-28

### Added

- Seed `people.timezone` from Pocket ID's OIDC `zoneinfo` claim on first login or while still on default `UTC` without overwriting explicit user preferences or failing on invalid values.
- Render exact-time event cards with `<time datetime="..." data-local-time>` and progressively format times and the Upcoming timezone label in the browser's local timezone.
- Adaptive per-issuer earnings confirmation deadlines (`confirmation_deadline_days`) learned from observed confirmed lead times, falling back to market-regime priors (US 7d, HKEX 9d, EU/UK/ASX 14d).
- Two-tier coverage status: `coverage_warnings` reports actionable faults and overdue unconfirmed earnings only, while `coverage_info` surfaces healthy contextual states (`newly_listed`, `awaiting_first_event`) inline on the Companies tab without amber alert fatigue.
- Inline confirmation lead-time hints (`Usually confirms ~N days prior`) on expected earnings cards in Upcoming when historical lead-time data exists.
- Deterministic SEC EDGAR identity and recent-IPO resolver (`resolve_sec_identity`) against `company_tickers.json` and `CIK*.json` with company-name collision guards, automatically backfilling missing `sec_cik` and verified `fy_end_month` on registration and sweep.
- Layer-1 content-hash gating (`layer1_hash`) on `websearch` sweeps to skip redundant LLM calls when official Q4/HKEX/ASX feeds are unchanged, plus a 4-hour HTTP-only `probe_near_earnings()` fast path that triggers a targeted single-issuer confirmation sweep when a feed changes within 14 days of expected earnings.

### Fixed

- Remove the cramped inline timezone dropdown/Save form on Upcoming when `digests_tab = false`, replacing it with a clean single-line summary (`Next 90 days · <timezone> · Manage email digests & alerts in Briefs`).
- Fix `.hub-inline-form` alignment, spacing, wrapping, and `<select>` width in `app.css`.
- Detect Q4 Inc investor-relations paths (`/events-and-presentations`, `/investor-events`) regardless of fetch mode and fall back to first-segment subpath bases when root `/feed/Event.svc` returns 404.

### Upgrade

- Action required: none.
- Rollback: compatible with `0.12.0`; no schema change.

## [0.12.0] - 2026-11-28

### Added

- Targeted failed-issuer retry on retry sweeps (with 4-hour backoff after repeated failed retries) so a single failing issuer no longer re-sweeps the entire catalogue every hour.
- Sweep-level transport circuit breaker that aborts early after 3 consecutive hub/transport failures (`NotStarted`, `model run failed`, `model run timed out`) and preserves full-sweep retry once connectivity returns.
- `stale_error` coverage warning when an issuer has `>= 3` consecutive fetch failures and no successful check in >72 hours.
- Layer-1 discovery fallback on failed `plain` fetches and automatic promotion from `plain` to `websearch` after repeated HTTP 403/202 WAF blocks.

### Fixed

- Allow standard 1-turn JSON validation repair (`allow_repair=True`) on `repair_rejected()`, skip repair calls for claims already covered by verified held events, and catch `repair_rejected()` failures so already-verified events are never discarded.

### Upgrade

- Action required: none.
- Rollback: compatible with `0.11.0`; no schema change.

## [0.11.0] - 2026-11-28

### Added

- Optional `[connections] digests_tab = false` and `digests_external_url` settings to hide the `Digests & alerts` tab and show an inline timezone selector + external link on `Upcoming` (default `digests_tab = true` preserves standalone behavior unchanged).
- Optional `pref_overrides` parameter on `notify.notices()` and `notify.prepare()` for host runtimes managing subscriptions externally.

### Fixed

- Fall back from MarkitDigital's 5-item-capped ASX JSON feed to ASX's full-year HTML announcements table (`www.asx.com.au`) when no historical results dates are returned, restoring cadence projection for ASX issuers with frequent routine filings.
- Filter already-covered rejected claims (exact-date matches against verified events, or past-dated claims already covered by a past event) out of `fetch_state.rejected` and sweep errors so redundant unverified claims do not raise false-positive coverage notices or mark sweeps failed.
- Scope web hub coverage notices to the Upcoming and Companies views rather than Digests & alerts and Calendar.

### Upgrade

- Action required: None.
- Rollback: Compatible with `0.10.1` with no schema changes.

## [0.10.1] - 2026-11-27

### Fixed

- Raise uvicorn HTTP keep-alive timeout to 65 seconds so reverse proxies can reuse idle upstream connections across 60-second windows without hitting the 5-second default timeout.

### Upgrade

- Action required: none.
- Rollback: compatible with 0.10.0.

## [0.10.0] - 2026-11-27

### Changed

- Serve the Earnings Watch web home at canonical root `/` using `signin-window 0.15.0` and permanently redirect legacy `GET /connections` and `GET /connections/` (`308`, `Cache-Control: no-store`, preserving query parameters) to `/` while keeping OIDC and POST action routes under `/connections/*`.

### Upgrade

- Action required: none.
- Rollback: compatible with 0.9.0; no schema change.

## [0.9.0] - 2026-11-27

### Added

- Add a lightweight ASX MarkitDigital public announcements discovery adapter (`providers/asx.py`, `providers/definitions/asx.toml`) for `XASX` issuers, converting announcement timestamps in `Australia/Sydney` and adding `markitdigital.com` to `_SHARED_PLATFORM_SUFFIXES`.
- Preserve `[Est.]` cadence projections when a sweep extraction fails, using both existing history and Layer 1 `historical_dates`, while persisting allowlist-sanitized `error_detail` and preserving `last_ok`/`last_agent_audit` in `fetch_state`.

### Fixed

- Align the plain-fetch extraction prompt with all supported corporate milestones (`earnings`, `earnings-call`, `agm`, `cmd`, `dividend`, `conference`, `trading-update`).
- Canonicalize AGM periods to the meeting date's calendar year, deduplicate same-day non-earnings aliases in `reconcile()` while preserving distinct subtypes (AGM vs EGM, regular vs special dividends, and `ex`/`record`/`pay` milestones), and remove superseded same-day duplicates in `Catalogue.commit_issuer()` even on non-authoritative sweeps.
- Widen `Source.hkex_stock_id` validation to 1–12 digits for 10-digit HKEX IPO stock IDs.
- Enable Q4 Inc discovery on `websearch` `/events-and-presentations` issuer IR URLs without `default.aspx` and short-circuit non-Q4 hosts when `Event.svc` does not return a `GetEventListResult` list.
- Suppress unverified `timing_candidate` rejections on past events (`date < today`) and clear stale single-source row-disagreement `timing_issue` flags on clean `ir-confirmed` re-verification.

### Upgrade

- Action required: none.
- Rollback: compatible with 0.8.1, 0.8.0, and 0.7.0; no schema change.

## [0.8.1] - 2026-11-27

### Fixed

- Fall back to the configured `browser` reader in `registration.register_pending()` and `heal.repair()` when an official IR page returns HTTP 403 or 5xx, wiring `Maintenance.browser` into both paths.
- Accept plain-text `navigate` responses in `McpBrowserReader.read()` instead of requiring a JSON object.

### Upgrade

- Action required: none.
- Rollback: compatible with 0.8.0; no schema change.

## [0.8.0] - 2026-11-27

### Changed

- Upgrade `signin-window[oidc]` from `0.4.17` to `>=0.14.0,<0.15`.
- Align the Connections web UI (Upcoming, Companies, Digests & alerts, Brief preview, Calendar, holdings import review and error pages) with the shared suite design: light and dark themes, elevated cards, ink primary buttons, calmer badges and callouts, collapsible coverage notices, sentence-case copy and a 390px mobile layout. Routes, forms and authorization are unchanged.
- Adopt `issuer-sources` v0.1.0, provenance CDN verification and library-targets v2.

### Added

- Support the optional `SIGNIN_WINDOW_SUITE` directory through `signin-window` 0.14.0: signed-in pages show a top bar with a group-filtered **Apps** switcher and account chip. Signed-out, refused and error pages never show it.

### Upgrade

- Action required: none. Optionally set `SIGNIN_WINDOW_SUITE` to enable the Apps switcher (see `docs/CONNECTIONS.md`). A sign-in that is mid-flight at the moment of upgrade is refused once and must be started again.
- Rollback: compatible with 0.7.0; existing browser sessions survive upgrade and rollback; no schema change.

## [0.7.0] - 2026-11-27

### Added

- Expand `EventType` with `conference` and `trading-update`, add `DatePrecision` (`exact`, `week_of`, `month`, `tentative`), and disambiguate recurring/multi-milestone dividend IDs.
- Emit `dividend`, `conference`, and `trading-update` in calendar plans and `.ics` feeds, prefix `expected` events with `[Est.] ` across UI and ICS, and display `week_of`/`month`/`tentative` date precision honestly.
- Add deterministic official discovery adapters: Q4 Inc JSON events and press releases (`providers/q4_ir.py`), HKEXnews board-meeting/AGM/dividend notices with bounded `pypdf` PDF extraction (`providers/hkexnews.py`, `providers/pdf.py`), SEC EDGAR `DEF 14A` and historical 8-K/6-K discovery (`providers/sec_edgar.py`), and `.ics`/JSON-LD/PDF support in `providers/generic_ir.py`.
- Add pure-engine historical cadence projection (`engine/cadence.py`) so active issuers without a confirmed upcoming earnings date maintain an `[Est.]` `expected` placeholder that automatically promotes on issuer confirmation and retires cleanly if unconfirmed past its date.
- Upgrade the IR Analyst research loop with hardened registrable apex-domain + official exchange scoping (`model/urls.py`, `transport.py`), 10-turn multi-surface checklist prompts with bounded Layer 1 official documents, 1-turn verification-rejection repair (`research.repair_rejected()`), rolling weekly deep audits, and `coverage_warnings` in `PersonService.status()` and Connections UI (respecting `include_holdings`).

### Fixed

- Fix combined results-and-conference-call classification in `engine/timing.py` and `engine/verify.py` so combined calendar rows remain `ir-confirmed` across multi-sweep reconciliations, and normalize comma-formatted US dates in `"Week of ..."` precision inference.

### Upgrade

- Action required: none.
- Rollback: compatible with 0.6.3, 0.6.2, 0.6.1, and 0.6.0; no schema change.

[0.7.0]: https://github.com/benjamin-di/earnings-watch/releases/tag/v0.7.0

## [0.6.3] - 2026-11-27

### Fixed

- Skip direct `IdentityDirectory` construction inside `notify.prepare()` when `directory_key_env` is unset in role-separated `worker` and `notifier` containers that share a config with `directory_url` set while intentionally withholding the directory API key; keep direct directory enforcement whenever the key is configured or a `directory` instance is passed.

### Upgrade

- Action required: none.
- Rollback: compatible with 0.6.2, 0.6.1, 0.6.0, 0.5.3, 0.5.2, 0.5.1, 0.5.0, 0.4.4, 0.4.3, 0.4.2, 0.4.1, 0.4.0, and 0.3.3; no schema change.

[0.6.3]: https://github.com/benjamin-di/earnings-watch/releases/tag/v0.6.3

## [0.6.2] - 2026-11-27

### Security

- Enforce `portfolio_admitted` consistently across `/mcp`, `PersonService`, `calendar.plan()`, `PersonService.unwatch()`, `/connections/unwatch`, `notify.prepare()`, `outbox.deliver()`, and CLI `notify` so revoked or unadmitted accounts cannot read, probe, mute, or receive emails for `holdings:*` follows.
- Sanitize event and document `<a href>` links in Connections UI with `_safe_url()` and validate `Event.source_url` / `ResultsLink.url` via `public_url()` (also rejecting empty userinfo and multicast IP literals/DNS responses).
- Add `"purpose"` domain separation to signed `calendar.plan` and `interests.preview` HMAC handles, validate/normalize and cap `accounts.mute()` rows, and return `401`/`403` (instead of `503`/`409`) for invalid subjects and revoked accounts while reserving `503` for upstream directory failures.
- Disable keep-alive connection pooling across redirect hops in `Transport.request()` and reset `User-Agent` per hop so cross-host CDN redirects perform fresh TLS hostname verification and never leak `sec_contact`.

### Fixed

- Handle `list[str]` as well as comma-separated `str` for SEC EDGAR `filings.recent.items`, and forward `sec_contact` across CLI downloads, registration, URL healing, and research `scope.json`.
- Throttle `polling.py` LLM research fallback (`offset >= 0`, 6-hour cooldown, attempt cap) and isolate `results_url` fetch failures; fix `CliRunner` `"result": null` handling and repair tool preservation; fix `worker.sweep_due()` so post-midnight retries do not skip the next daily `23:10 UTC` sweep.
- Anchor `evidence_verifies()` on alphanumeric boundaries, support optional commas and US/non-US slash dates in `dates_in_evidence()`, wire `check_timing_candidates()` into `Maintenance.sweep()`, require explicit `removal_overrides` for `MAX_AUTO_REMOVALS` holds, fix `period_consistent()` `H1`/`H2` <-> `Q2`/`Q4` equivalence, `_AS_AT_RE` day/quarter parsing, `with_legacy_evidence()` `PAST` preservation, `timing_search.py` `UTC±N`/`GMT±N` offset rejection, and `results_from_calls` retention.
- Persist canonical `sources.exchange` in `sync_holdings()`, propagate `(ticker, exchange)` updates per-row in `Catalogue.put_source()`, fix `PersonalStore.unwatch(..., exchange="")` wildcard deletion, align `legacy.reconcile()` / `notify.event_notices()` baseline keys, use a 24-hour UTC follow-up window in `notify.notices()`, map `DocRoleLiteral` aliases in `PersonService.documents()`, normalize exchanges in `interests._match_sources()`, strip whitespace in `settings.load()` list env vars, and offload blocking SQLite calls in async HTTP/Connections handlers.

### Upgrade

- Action required: none.
- Rollback: compatible with 0.6.1, 0.6.0, 0.5.3, 0.5.2, 0.5.1, 0.5.0, 0.4.4, 0.4.3, 0.4.2, 0.4.1, 0.4.0, and 0.3.3; no schema change.

[0.6.2]: https://github.com/benjamin-di/earnings-watch/releases/tag/v0.6.2

## [0.6.1] - 2026-11-27

### Fixed

- Add `METHOD:PUBLISH`, `NAME:Earnings Watch`, and `X-WR-CALNAME:Earnings Watch` to rendered `.ics` feeds plus `Content-Disposition: inline; filename="earnings-watch.ics"` on `/calendar/{token}.ics` so calendar apps display `Earnings Watch` instead of the raw 64-character feed token.
- Remove the broken `Add to Outlook` web deep link (`outlook.live.com` fails for Microsoft 365 accounts and `jsmvvmdeeplink` drops `rru=addsubscription` across auth redirects), leaving the reliable copyable `https://` link (with a short Outlook **Add calendar → Subscribe from web** hint on Windows) and the `webcal://` button on macOS/iOS/other platforms.

### Upgrade

- Action required: none.
- Rollback: compatible with 0.6.0, 0.5.3, 0.5.2, 0.5.1, 0.5.0, 0.4.4, 0.4.3, 0.4.2, 0.4.1, 0.4.0, and 0.3.3; no schema change.

[0.6.1]: https://github.com/benjamin-di/earnings-watch/releases/tag/v0.6.1

## [0.6.0] - 2026-11-27

### Added

- Owned `1080px` responsive Earnings Watch web shell (`ui.hub_page`) with external `/connections/assets/{app.css,app.js}` under strict `script-src 'self'; style-src 'self'` CSP, preserving `BrowserAuth` for OIDC, cookies, and origin verification.
- Unified Companies list merging overlapping portfolio holdings and watchlist entries by `(ticker, exchange)` into responsive card rows with instant client-side search and `All / Portfolio Holdings / Watchlist / Muted` filtering.
- Progressive-enhancement JSON mutations (`Accept: application/json`) that sync every `input[name="revision"]` in the DOM, preserve scroll position, show live status updates and inline errors, and retain full no-JS `303`/`409` HTML form fallbacks.

### Fixed

- Clean up event titles and summaries (`2027 Dividend`, `2026 AGM`, `Q4 Results`) to eliminate redundant period/type repetition.
- Stop auto-clearing `seen_seq` on `Upcoming` GET so `Changed` badges persist across refreshes until explicitly acknowledged via `Mark changes seen`.
- Fix mobile (`<= 640px`) company row wrapping, unify `Digests & Alerts` into a single `Save preferences` form with a `00:00`–`23:00` hour selector, and confirm calendar link copies with `"Link copied"`.

### Upgrade

- Action required: none.
- Rollback: compatible with 0.5.3, 0.5.2, 0.5.1, 0.5.0, 0.4.4, 0.4.3, 0.4.2, 0.4.1, 0.4.0, and 0.3.3; no schema change.

[0.6.0]: https://github.com/benjamin-di/earnings-watch/releases/tag/v0.6.0

## [0.5.3] - 2026-11-26

### Fixed

- Omit the `webcal://` "Subscribe in calendar app" button on Windows clients (where New Outlook's protocol handler strips `webcal:` to `//host/...` and rejects it as an invalid URL), and show a clear New Outlook for Windows hint directing users to "Add to Outlook" or the copyable `https://` link while keeping `webcal://` on macOS, iOS, and other platforms.

### Upgrade

- Action required: none.
- Rollback: compatible with 0.5.2, 0.5.1, 0.5.0, 0.4.4, 0.4.3, 0.4.2, 0.4.1, 0.4.0, and 0.3.3; no schema change.

[0.5.3]: https://github.com/benjamin-di/earnings-watch/releases/tag/v0.5.3

## [0.5.2] - 2026-11-26

### Added

- Enrich notification outbox payloads (`results`, `urgent`, `brief`, `weekly_brief`) with user `timezone`, `has_holdings`, and per-event `why_followed` and `issuer_name` so downstream mail renderers format local times and data-driven holding badges accurately.
- Add non-mutating `GET /connections/?view=preview` (with upfront `include_holdings` gating) and a per-user `Recent Earnings Deliveries` table on the Digests tab (prioritizing active `pending`/`unknown` rows and excluding legacy/migration rows).

### Upgrade

- Action required: none.
- Rollback: compatible with 0.5.1, 0.5.0, 0.4.4, 0.4.3, 0.4.2, 0.4.1, 0.4.0, and 0.3.3; no schema change.

[0.5.2]: https://github.com/benjamin-di/earnings-watch/releases/tag/v0.5.2

## [0.5.1] - 2026-11-26

### Fixed

- Fix the Calendar tab's "Add to Outlook" link to use Outlook's `rru=addsubscription` web subscribe deep link and add a `webcal://` calendar app subscription button.
- Replace the Digests & Alerts timezone `<input list="timezones">` with a full IANA `<select>` dropdown (Common + All timezones) so changing the timezone no longer filters to only the currently saved value.
- Improve new/untracked company onboarding on the Companies tab: normalize common exchange aliases (`NASDAQ`, `NYSE`, `HKEX`, `LSE`, `TSE`, etc.) to ISO 10383 MICs, add a "Request new company" popover supporting optional company name and official IR URL hints, show clear guidance when an untracked company name is entered without a ticker or ISIN, and preserve the active tab on 409 error return links.

### Upgrade

- Action required: none.
- Rollback: compatible with 0.5.0, 0.4.4, 0.4.3, 0.4.2, 0.4.1, 0.4.0, and 0.3.3; no schema change.

[0.5.1]: https://github.com/benjamin-di/earnings-watch/releases/tag/v0.5.1

## [0.5.0] - 2026-11-26

### Added

- Unified `1080px` zero-JS 4-tab Company Hub Web UI (`Upcoming`, `Companies`, `Digests & Alerts`, `Calendar`) using native HTML Popover API with strict `portfolio_admitted` holdings isolation across UI, CSV import, and `.ics` feeds.
- Read-only bearer-authenticated `GET /internal/targets` and `GET /internal/library-targets` endpoints, plus opt-in `[integrations.news_digest]` user preferences stored in `profiles.settings` (zero schema migration, `PRAGMA user_version=3`).
- Pure-stdlib HTML/text email renderer (`render.py`), TLS-only SMTP delivery (`notify --channel smtp --all`), and `weekly_brief` notifications.
- Multi-user onboarding improvements, symbol/exchange normalization (`.DE`, `BRK.B`, ISIN), partial CSV import, and `Source` `hkex_stock_id`/`lei` fields.

### Fixed

- Recognize combined results-and-call rows in `timing.call_only`.

### Upgrade

- Action required: none.
- Rollback: compatible with 0.4.4, 0.4.3, 0.4.2, 0.4.1, 0.4.0, and 0.3.3; no schema change.

[0.5.0]: https://github.com/benjamin-di/earnings-watch/releases/tag/v0.5.0

## [0.4.4] - 2026-11-26

### Fixed

- Cap automatic removals during an authoritative sweep to 3 per pass before calling `commit_issuer()` so multi-event `removal-held` expirations drain cleanly across consecutive sweeps instead of permanently wedging the issuer on `automatic removal cap exceeded`.

### Upgrade

- Action required: none.
- Rollback: compatible with 0.4.3, 0.4.2, 0.4.1, 0.4.0, and 0.3.3; no schema change.

[0.4.4]: https://github.com/benjamin-di/earnings-watch/releases/tag/v0.4.4

## [0.4.3] - 2026-11-26

### Fixed

- Add a 60-minute cooldown before `worker.sweep_due()` retries a completed failed sweep (`exit != 0`) so transient source failures run `docs_only` ticks instead of re-sweeping every 10 minutes.
- Keep `claims_rejected` recorded in run diagnostics and `fetch_state` without failing the entire sweep's exit code (`exit=3`) when no source fetch or runner error occurred.
- Instruct extraction and research prompts to use IANA timezone names (such as `America/New_York` or `Europe/London`) for `release_tz` rather than abbreviations.

### Upgrade

- Action required: none.
- Rollback: compatible with 0.4.2, 0.4.1, 0.4.0, and 0.3.3; no schema change.

[0.4.3]: https://github.com/benjamin-di/earnings-watch/releases/tag/v0.4.3

## [0.4.2] - 2026-11-25

### Fixed

- Prevent `notify.notices()` from enqueueing a fresh `:initial` results notification when an event already has a verified release document recorded at or before the subscriber's baseline cutoff, and compare timestamps as UTC instants rather than raw strings.
- Seed `suppressed_by_migration` markers in `archive_effects()` for legacy events with `results_emailed_at` so later document discovery cannot re-send pre-migration results without claiming a native `sent` delivery.

### Upgrade

- Action required: none.
- Rollback: compatible with 0.4.1, 0.4.0, and 0.3.3; no schema change.

[0.4.2]: https://github.com/benjamin-di/earnings-watch/releases/tag/v0.4.2

## [0.4.1] - 2026-11-23

### Fixed

- Pass `--platform "linux/$ARCH"` to `docker image inspect` in the release smoke job so multi-arch `arm64` OCI label verification reads the pulled platform manifest on Docker Engine 29+.

### Upgrade

- Action required: none.
- Rollback: compatible with 0.4.0 and 0.3.3; no schema change.

[0.4.1]: https://github.com/benjamin-di/earnings-watch/releases/tag/v0.4.1

## [0.4.0] - 2026-11-23

### Added

- Show the producing build on Connections pages and in native MCP server information.
- Attribute retained application diagnostics to the packaged build and process while preserving command results and protocol output.

### Fixed

- Remove internal side-effect prefixes (`R0.`/`R1.`) from MCP tool descriptions and add explicit tool titles, parameter descriptions, enum literals, and lean input schemas across all ten MCP tools.
- Return MCP tool errors with `isError: true` while preserving the closed JSON error envelope.
- Retain safe CLI guidance and failure stack locations, and restore source stamps after package qualification.
- Preserve native Rich render hooks, subclass print options and enclosing host capture during diagnostic attribution.

### Upgrade

- Action required: none.
- Rollback: compatible with 0.3.3; no schema change.

[0.4.0]: https://github.com/benjamin-di/earnings-watch/releases/tag/v0.4.0

## [0.3.3] - 2026-11-04

### Fixed

- Exclude internal review records from the maintained source tree.

### Upgrade

- Action required: none.
- Rollback: compatible with 0.3.2; no schema change.

[0.3.3]: https://github.com/benjamin-di/earnings-watch/releases/tag/v0.3.3

## [0.3.2] - 2026-11-02

### Fixed

- Publish backups only after completion so failed or interrupted copies can be retried, and create restored databases with private file permissions.
- Preserve explicit timezone offsets and fractional seconds in SEC filing acceptance timestamps.
- Represent timed calendar-feed milestones without an invalid end equal to their start; all-day events keep their next-day end.
- Use a CSV row's ISIN when its ticker contains only whitespace, preserving that holding in the import preview.
- Return HTTP 503 when the database integrity check fails.
- Refresh pending daily briefs with current facts and documents after transport-readiness delays; uncertain submissions remain immutable.
- Reject researched source keys that already identify a different issuer instead of overwriting that issuer's catalogue entry.

### Upgrade

- Action required: none.
- Rollback: compatible with 0.3.1; no schema change.

[0.3.2]: https://github.com/benjamin-di/earnings-watch/releases/tag/v0.3.2

## [0.3.1] - 2026-11-02

### Fixed

- Publish the 0.3.0 changes; this release has no behaviour change from 0.3.0.

### Upgrade

- Action required: none.
- Rollback: compatible with 0.2.2; calendar plans issued by 0.3.x must be re-requested after rollback.

[0.3.1]: https://github.com/benjamin-di/earnings-watch/releases/tag/v0.3.1

## [0.3.0] - 2026-11-02

### Changed

- `earnings_unwatch` adds `still_held: true` when the manual follow was removed but a holding keeps the company visible.
- An all-exchange mute shows "Unmute all exchanges" in Connections.

### Added

- Optional `codex_base_url` and `codex_key_env` route the Codex backend through an OpenAI Responses-compatible endpoint while keeping `--ignore-user-config`; requests retry at most twice, and an endpoint that is unreachable or failing before any output falls back to the next backend within seconds; a run that already produced output is not repeated.
- Claude Code receives `CLAUDE_CODE_MAX_RETRIES` from the environment.

### Fixed

- Do not read a numeric date such as 12.05.2027 as a publication time.
- Bind a quoted date without a year to its reporting period, and honour an explicit year written after a dotted month (`31 Jul. 2025`).
- Map "as at" period ends to the configured fiscal year, matching "as of".
- Poll HKEXnews only for Hong Kong listings; numeric tickers on other exchanges use their issuer pages.
- Stop model-backed document research once a release is verified.
- Fail once on a redirect without a new location instead of repeating the request.
- Accept a calendar acknowledgement when only unrelated events changed, avoiding duplicate external entries.
- Let Unmute clear a mute set for all exchanges; removing a watchlist row no longer mutes a separate holding.
- Skip CSV rows without a ticker or ISIN; show plain messages for non-UTF-8 uploads and unknown time zones.
- Apply the model timeout while sending large prompts, fall back when a CLI refuses before reading, end leftover model child processes, and retry another backend only for explicit sign-in or account-limit refusals.
- `health` and `doctor` exit 1 when the database integrity check fails.
- `upcoming` accepts `--cursor` and `--ticker`; a missing or unavailable database (exit 3) and malformed source files (exit 1) report JSON errors instead of tracebacks.

### Upgrade

- Action required: none.
- Rollback: compatible with 0.2.2; calendar plans issued by 0.3.0 must be re-requested after rollback (handles last 30 minutes).

[0.3.0]: https://github.com/benjamin-di/earnings-watch/releases/tag/v0.3.0

## [0.2.2] - 2026-10-31

### Fixed

- Explain ambiguous watchlist tickers in Connections and require an exchange before saving.
- Accept CSV identity headers regardless of case or surrounding spaces; reject duplicate identity columns before importing holdings.
- Accept single-column ticker/ISIN CSV files and identity columns after other columns; preserve preview and per-person replacement boundaries.
- Preserve plaintext holdings imports across CR, LF and CRLF line endings.

### Upgrade

- Action required: none.
- Rollback: compatible with 0.2.1.

[0.2.2]: https://github.com/benjamin-di/earnings-watch/releases/tag/v0.2.2

## [0.2.1] - 2026-10-31

### Fixed

- Align MCP Registry metadata with the released package version.
- Permit the public Outlook subscription host in sanitized release exports so calendar setup ships with the Connections website.

### Upgrade

- Action required: none.
- Rollback: compatible with 0.2.0.

[0.2.1]: https://github.com/benjamin-di/earnings-watch/releases/tag/v0.2.1

## [0.2.0] - 2026-10-31

### Changed

- Personalize default event, change and document reads from each person's holdings and watchlist, with localized summaries, certainty and freshness.
- Replace the `weekly_earnings_brief` prompt with `earnings_briefing` and retain `results_brief` and `sync_to_my_outlook`.
- Require explicit event selection for new Outlook plan/ack operations; preserve previously delegated entries when unfollowing.

### Added

- Add an optional Connections website with PKCE sign-in, private holdings previews, watchlists, persistent mutes and notification settings.
- Add revocable private calendar subscriptions and copy/subscribe controls.
- Add results-out mail, useful local daily briefs and coalesced urgent timing changes through an external transport with durable uncertain-submission recovery.
- Add exact-subject directory admission, stopped-writer external-effect baselines and database-bound cursors that invalidate after restoration.

### Upgrade

- Action required: stop writers, back up the database and signing key, then run `earnings-watch init` to upgrade schema 1/2 to 3. Configure optional Connections, directory and transport settings before enabling them; reconnect clients to refresh the prompt list.
- Rollback: schema 3 is incompatible with 0.1.0. Restore the separately rehearsed database/signing-key backup with all writers stopped, or fix forward; an image rollback alone does not restore data.

## 0.1.0

Initial standalone CLI, Python API and MCP server. Shared SQLite facts with personal follows, delegated calendar plans and durable delivery state; deterministic date/timing verification; official release polling, document links and opt-in downloads; standalone and gateway HTTP authentication; separate serving and maintenance images.

Candidate audit fixes preserve revisions and download receipts across catalogue
retirement, cover the full release-polling window, keep accepted documents after
partial provider failures, align date boundaries to UTC, treat disabled models
as intentional, and harden interrupted HTTP requests and download integrity.
Existing schema-1 candidates upgrade explicitly through `init`; see operations.

- Preserve legacy polling, document verification and reviewed overrides during
  migration; block external effects until explicit reconciliation, and export
  current-state compatibility projections with retained rollback evidence.
- Bind concurrent image builds to their own builders so one completed job cannot
  stop another job's qualification or release build.

[0.2.0]: https://github.com/benjamin-di/earnings-watch/releases/tag/v0.2.0
