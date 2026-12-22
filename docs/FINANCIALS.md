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
