# /// script
# requires-python = ">=3.12"
# dependencies = ["earnings-watch>=0.58.0,<0.59"]
# ///
"""Run with uv run examples/timing.py. No account, database or live issuer needed."""

import logging
from datetime import date

from earnings_watch.calendar import desired
from earnings_watch.engine.verify import verify_claims
from earnings_watch.model.events import ExtractClaim
from earnings_watch.model.sources import Source

original = (
    "Q3 2026 results will be published on 28 December 2026. "
    "The investor call starts at 09:00 America/New_York."
)
updated = original.replace("28 December 2026.", "28 December 2026 at 07:00 America/New_York.")
company = Source(
    key="example-components",
    ticker="EXAMPLE",
    issuer="Example Components",
    name="Example Components",
    calendar_url="https://issuer.example/calendar",
    fetch="plain",
    period_scheme="calendar-q",
    fy_end_month=12,
)


def show_calendar(notice: str, proposed_results_time: str) -> None:
    claims = [
        ExtractClaim(
            type=event_type,
            timing_kind=kind,
            period="Q3 2026",
            date=date(2026, 12, 28),
            release_time=proposed_results_time if event_type == "earnings" else "09:00",
            release_tz="America/New_York",
            evidence=notice,
            source_url=company.calendar_url,
        )
        for event_type, kind in [("earnings", "publication"), ("earnings-call", "investor-call")]
    ]
    # Replay the notice as of a fixed date so the example never ages out.
    result = verify_claims(claims, company, notice, today=date(2026, 12, 21))
    rows = [dict(event.model_dump(mode="json"), revision=1) for event in result.events]
    for entry in desired(rows):
        start = entry["start"] + (" (all day)" if entry["all_day"] else "")
        print(entry["title"], start, sep="  ")


if __name__ == "__main__":
    logging.basicConfig(level=logging.ERROR)
    # Simulate an extractor proposing the call time for both events in the first notice.
    print("Original announcement")
    show_calendar(original, "09:00")
    print("Updated announcement")
    show_calendar(updated, "07:00")
