from typing import Any

_ERROR_GUIDANCE: dict[str, tuple[bool, str, str]] = {
    "invalid_argument": (
        False,
        "none",
        "Check the parameter names, formats, and bounds, then retry.",
    ),
    "not_found": (
        False,
        "none",
        "Verify the ticker, source_key, or ID using earnings_watchlist or earnings_upcoming.",
    ),
    "unauthorized": (
        False,
        "human_account_check",
        "Confirm your account is admitted to Earnings Watch.",
    ),
    "over_cap": (
        False,
        "none",
        "Narrow the query (smaller limit, fewer tickers, concise response_format, or include filter).",
    ),
    "conflict": (
        False,
        "none",
        "Re-read the latest state before retrying.",
    ),
    "stale_plan": (
        False,
        "none",
        "Request a fresh plan with earnings_calendar_plan and re-apply.",
    ),
    "rate_limited": (
        True,
        "retry_later",
        "Wait briefly and retry once.",
    ),
    "unavailable": (
        True,
        "retry_later",
        "The backing store or directory is temporarily unavailable; retry shortly.",
    ),
    "temporarily_unavailable": (
        True,
        "retry_later",
        "The service is temporarily unavailable; retry shortly.",
    ),
}


class EarningsError(Exception):
    def __init__(self, code: str, message: str, **detail: Any):
        super().__init__(message)
        self.code, self.message, self.detail = code, message, detail

    def envelope(self) -> dict[str, Any]:
        return {"ok": False, "error": {"code": self.code, "message": self.message, **self.detail}}

    def mcp_envelope(self) -> dict[str, Any]:
        retryable, action, next_step = _ERROR_GUIDANCE.get(
            self.code, (False, "none", "Check the request parameters and try again.")
        )
        return {
            "ok": False,
            "error": {
                "code": self.code,
                "message": self.message,
                "retryable": retryable,
                "action": action,
                "next_step": next_step,
                **self.detail,
            },
        }
