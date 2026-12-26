# /// script
# requires-python = ">=3.12"
# dependencies = ["earnings-watch>=0.58.0,<0.59"]
# ///
"""Run with uv run examples/timing.py. No account, database or live issuer needed."""

import logging
from datetime import date

from earnings_watch.engine.verify import verify_claims
from earnings_watch.model.events import ExtractClaim
from earnings_watch.model.sources import Source

notice = (
    "Q3 2026 results will be published on 28 December 2026. "
    "The investor call starts at 09:00 America/New_York."
)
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


def main() -> None:
    # Simulate an extractor assigning the only clock in the notice to both events.
    claims = [
        ExtractClaim(
            type=event_type,
            timing_kind=kind,
            period="Q3 2026",
            date=date(2026, 12, 28),
            release_time="09:00",
            release_tz="America/New_York",
            evidence=notice,
            source_url=company.calendar_url,
        )
        for event_type, kind in [("earnings", "publication"), ("earnings-call", "investor-call")]
    ]
    # Replay the notice as of a fixed date so the example never ages out.
    result = verify_claims(claims, company, notice, today=date(2026, 12, 21))
    for event in result.events:
        clock = f"{event.release_time} {event.release_tz}" if event.release_time else "time unknown"
        print(f"{event.date}  {event.type:<13}  {clock}")


if __name__ == "__main__":
    # The intentionally rejected clock is shown in the output below.
    logging.basicConfig(level=logging.ERROR)
    main()
