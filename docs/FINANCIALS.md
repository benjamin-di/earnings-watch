# How financial figures are checked

Standardized financials combine filed XBRL (tier 1) with figures read from issuer spreadsheets,
PDFs and HTML filings (tier 2) and grounded model extraction (tier 3).

## What `verified` means

A tier 2 figure is `verified` only when one of these holds:

- filed XBRL reports the same figure for the same period, within 3%;
- the same labelled row matches filed XBRL in the periods that have it, and nobody filed this one;
- it reconciles inside its own document: assets equal liabilities plus equity, or capital divided
  by risk-weighted assets equals the stated ratio.

Everything else is `unverified`. That includes figures an issuer defines differently from the
filing, such as net instead of gross fee income.

An unverified quarterly figure from a workbook can carry `release_match`: the line of the issuer's
own results release for that quarter that prints the same number, to at least three digits, next
to the same label. It is evidence to read, not a verification, because plain text does not say
which column, entity or basis a number belongs to. A sheet only gets such lines when several of
its figures are new in their own quarter while the releases of the quarter and the year before
are known, which makes a sheet read in the wrong columns unlikely.

## What is withheld

Figures that cannot be true are left out and listed under `withheld` with a reason: a ratio
outside its possible range, a period that has not ended, a balance sheet total that contradicts
the filing, or a size far from the issuer's other figures. A visible gap is preferred to a wrong
number.

## Reading spreadsheets

- Divisions never stand in for the group. An explicit group sheet wins, then the largest one.
- Units come from the nearest caption, corrected for number formats that hide thousands.
- Percentages follow the cell's number format, then the row as a whole.
- Columns that compare periods ("Q3 vs. Q2", "% change") are skipped.
- When an issuer files under both US GAAP and IFRS, one standard is used per period.

Stored figures are rebuilt once from the retained original files after an extractor change. A
file missing from storage stays pending until it is available again.

## Latest results

`latest_results` in `earnings_company_brief`, and the card above the financial statements, show
the newest quarter or half year with its headline lines against the same period a year earlier.

![Alphabet Inc. latest results card and verified Consolidated Statements of Income](images/alphabet-financials.png)

- Amounts change in percent, ratios and margins in percentage points. Where a percentage would
  mislead, because a profit became a loss or the other way round, the change is given in words.
- Nothing is compared across currencies, or when the two period ends are not a year apart.
- A line is `unverified` when any value behind it is, including the parts of a margin or of a
  calculated quarter.
- `revenue_drivers` names the segments that moved revenue. It is only present when the segments
  match the headline in both years, explain its change, and carry the same names.
- `newer_report` appears when the issuer has published a later period whose figures are not in
  the library yet. An estimated date that has passed is not taken as publication.

## Guidance

For US issuers `latest_results` also compares revenue with what the company itself had guided.
`guidance` is the range from the release of the quarter before, with `verdict` above, within or
below. `outlook` is the range for the next quarter. Both keep the sentence they were read from.

- Only total revenue for the next quarter counts: no segments, no "core" sales, no full years.
- `basis` is `amount` for a stated range and `growth` when the range is worked out from a stated
  growth rate in reported dollars and the filed revenue of the year before.
- When a release makes two statements that disagree, nothing is shown.

## Operating measures

Remaining performance obligations, deferred revenue, purchase commitments and inventory by stage
come from the issuer's own SEC tags, under `kpi:` keys. Read them as the issuer defines them:
remaining performance obligations often leave out contracts of a year or less, so they are not an
order book. Only values dated at the period end count, and a change is only shown when both
years use the same tag.

## Interim reports of foreign issuers

Foreign issuers tag only their annual reports. About ten headline lines of their quarters are read
from the tables of the 6-K report, under rules that prefer a gap to a wrong figure:

- A value belongs to the column it is printed in, and that column needs one full date and one
  period length. The table must name one currency and one unit.
- The income statement and the balance sheet must add up, and the balance sheet must repeat the
  year end the issuer has tagged.
- These figures are shown as printed. They are not combined with other documents, so no fourth
  quarter and no trailing twelve months are calculated from them.

## Book value of banks

Tangible book value is ordinary shareholders' equity less intangible assets.

- Ordinary equity leaves out minority interests and perpetual capital instruments (AT1). Where a
  bank prints no total, it is the sum of its parts: capital, premium, reserves and the year's
  profit, less interim dividends and treasury shares.
- If only reported equity is available without a balance sheet breakdown, it can support a
  return on reported equity. Ordinary book value and its price multiple stay blank.
- Some banks, among them French ones, print perpetual capital inside another equity line. It is then
  taken from the statement of changes in equity of the annual report, where the bank tags it. Between
  two annual reports, or without such a tag, it stays in ordinary equity, which makes tangible book
  value too high and the price multiple on it too low.
- Intangible assets are the bank's own total line, or goodwill plus every other intangible line,
  software included. When a bank groups tangible and intangible fixed assets, goodwill alone
  is insufficient. A French annual report can supply the net intangible amount from a note in
  millions of euros if the date and total match the tagged line and gross less depreciation
  agrees with net. Without a reliable split, tangible book value stays blank.
- The quarterly reader can reconcile a consolidated balance sheet to the last annual report
  using a results PDF, the same workbook's group equity table or a standalone 6-K. It checks
  currency, column dates, the prior year's ordinary and tangible book values and the current
  equity breakdown. A rounded workbook panel can supply the principal of perpetual instruments.
  The balance sheet supplies the more precise equity and intangible amounts. A standalone
  interim balance stays within its filing. It cannot supply missing lines to other statements.
- Net income is the part that belongs to the shareholders of the parent. The total including
  minority owners is used only where a report tags no split.
- Bank Comps shows both dates when net income and the balance sheet cover different periods.
  P/E and zero-growth implied cost of equity use trailing ordinary profit and market
  capitalization in the same currency. When annual and comparative interim statements agree,
  an adjusted measure can deduct accrued AT1 coupons from parent profit using the same
  annual plus current year-to-date less prior year-to-date calculation for both. The evidence
  identifies that adjustment separately from statutory EPS.
- ROE and RoTBV each require comparable opening and closing balances a year apart. When
  an interim filing combines tangible and intangible assets, the ordinary equity balances
  can support ROE while price to tangible book retains its dated annual denominator.
  A dated consolidated reconciliation can replace a carried intangible deduction when the
  balance sheet totals, equity components and ordinary book value agree.
- Phased-in and fully implemented CET1 ratios keep separate reporting bases. For the same
  date and verification status the comparison prefers the phased-in ratio. An issuer's explicit
  distance to the maximum distributable amount (MDA) threshold can include an AT1 shortfall.
  It takes precedence over subtracting the requirement from CET1 if the date, reporting basis
  and arithmetic agree. Conflicting figures leave headroom blank. Repetition by the same
  issuer does not independently verify a figure.
- For calendar-quarter issuers the results page can lead to one same-host regulatory
  archive. The reader checks dated group KM1 disclosures in PDFs and spreadsheets. It
  distinguishes pro forma figures from regulatory figures and uses the tightest supported
  CET1, Tier 1 or total capital constraint. A future requirement cannot set current headroom.
- Bank Comps shows the balance sheet date of each bank. After 16 months without a newer one the
  valuation columns stay empty.

Tables read from the text of a tagged annual report must show the total assets the bank tagged; a
factor of a thousand or a million is corrected, anything else is left out.

A PDF table is used only if its column dates are possible and distinct. A report without a
publication date is read by the period it is about.
