# /// script
# requires-python = ">=3.12"
# dependencies = ["earnings-watch>=0.58.1,<0.59"]
# ///
"""Compare two short filing excerpts locally, or run with no arguments for a sample."""

import argparse
from pathlib import Path

from filings_library.search import compute_section_diff, render_diff_markdown

MAX_CHARS = 10_000


def read_excerpt(path: Path) -> str:
    with path.open(encoding="utf-8-sig") as stream:
        text = stream.read(MAX_CHARS + 1)
    if len(text) > MAX_CHARS:
        raise ValueError(f"{path} exceeds {MAX_CHARS:,} characters. Select a shorter excerpt.")
    if not text.strip() or any(not (c.isprintable() or c.isspace()) for c in text):
        raise ValueError(f"{path} must contain a nonempty plain-text excerpt.")
    return text


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "files", metavar="FILE", nargs="*", type=Path, help="older then newer UTF-8 text"
    )
    files = parser.parse_args().files
    if not files:
        old = "Our largest customer represented 12% of sales."
        new = "Our largest customer represented 27% of sales."
    elif len(files) == 2:
        try:
            old, new = map(read_excerpt, files)
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
    else:
        parser.error("Supply both an older and a newer file, or neither for the sample.")

    diff = compute_section_diff(old, new, changes_only=True)
    # The library caps output at 250 blocks even when the character limit wasn't hit.
    if diff["truncated"] or len(diff["hunks"]) >= 250:
        parser.error("Too many changes to display reliably. Compare shorter excerpts.")
    print(render_diff_markdown(diff) or "No text changes found.")


if __name__ == "__main__":
    main()
