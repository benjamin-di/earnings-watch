"""Browser return paths shared by the standalone and combined applications."""

import re


def browser_return_path(path: str) -> bool:
    return bool(
        re.fullmatch(r"/(?:filings(?:/|\?company=[A-Za-z0-9_-]{1,32})?|d/[a-f0-9]{24})", path)
    )
