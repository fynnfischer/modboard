"""Whether the Anthropic account can pay for a sync, and what to tell the user.

Two failures stop every model call the same way: an empty credit balance and a
key Anthropic no longer accepts (deleted, disabled, mistyped). Neither is worth
retrying, and both are cheaper to find out about *before* the sync downloads a
semester's files and rebuilds the database. ``check_account`` sends the
smallest request there is -- one word in, at most one token out, on the
screening model -- and turns those failures into an ``AccountProblem``.

The same classification is used mid-sync, by both model passes, so a balance
that runs out halfway produces the same message as one that was empty from
the start.
"""

from __future__ import annotations

from typing import Any

from ..config import SCREEN_MODEL
from ..logs import get_logger

log = get_logger("account")

#: Substrings of an API error meaning the balance is used up.
CREDIT_MARKERS = ("credit balance is too low",)

#: Substrings of an API error meaning the key is not accepted.
KEY_MARKERS = (
    "invalid x-api-key",
    "authentication_error",
    "permission_error",
    "could not resolve authentication method",
)

#: Every marker after which no further call can succeed.
FATAL_ERROR_MARKERS = CREDIT_MARKERS + KEY_MARKERS

#: Where to add credits, and where keys are managed.
BILLING_URL = "https://console.anthropic.com/settings/billing"
KEYS_URL = "https://console.anthropic.com/settings/keys"

#: Seconds the check may take before the sync goes ahead without it.
CHECK_TIMEOUT = 20

#: What the user reads, by kind. Short: the screen adds what to do next.
MESSAGES = {
    "credits": (
        "Your Anthropic credit balance is empty, so Modboard cannot read your "
        "course documents. Add credits in the Anthropic Console, then sync again."
    ),
    "api_key": (
        "Anthropic does not accept your API key any more. It may have been "
        "deleted or disabled in the Anthropic Console. Enter a new key, then "
        "sync again."
    ),
}

#: The one-line form, for the stage's detail.
SHORT = {"credits": "Credit balance empty", "api_key": "API key not accepted"}


class AccountProblem(Exception):
    """The account cannot pay for model calls; ``kind`` says why."""

    def __init__(self, kind: str, api_message: str = "") -> None:
        super().__init__(MESSAGES[kind])
        self.kind = kind
        self.api_message = api_message

    def as_dict(self) -> dict[str, Any]:
        """What the sync state carries to the frontend."""
        return {
            "kind": self.kind,
            "message": MESSAGES[self.kind],
            "url": BILLING_URL if self.kind == "credits" else KEYS_URL,
        }


def classify(error: Any) -> str | None:
    """``"credits"``, ``"api_key"`` or ``None`` for an exception or message."""
    status = getattr(error, "status_code", None)
    if status in (401, 403):
        return "api_key"
    text = str(error).lower()
    if any(marker in text for marker in CREDIT_MARKERS):
        return "credits"
    if any(marker in text for marker in KEY_MARKERS):
        return "api_key"
    return None


def problem_for(error: Any) -> AccountProblem | None:
    """An ``AccountProblem`` when ``error`` is one, else ``None``."""
    kind = classify(error)
    return AccountProblem(kind, str(error)) if kind else None


def check_account(api_key: str | None = None, *, model: str = SCREEN_MODEL) -> None:
    """Raise ``AccountProblem`` when the key or the balance cannot pay for a sync.

    Anything else -- a network error, rate limit, overload -- is logged and
    let through: those pass, and the stages that need the network report them
    better than a guess here would.
    """
    import anthropic

    from .screen import resolve_api_key

    try:
        client = anthropic.Anthropic(
            api_key=api_key or resolve_api_key(), max_retries=1, timeout=CHECK_TIMEOUT
        )
        client.messages.create(
            model=model, max_tokens=1, messages=[{"role": "user", "content": "ok"}]
        )
    except (anthropic.APIStatusError, TypeError) as exc:
        # TypeError: the SDK found no key at all.
        problem = problem_for(exc)
        if problem:
            log.error("account check failed (%s): %s", problem.kind, exc)
            raise problem from exc
        log.warning("account check inconclusive, continuing: %s", exc)
    except anthropic.APIError as exc:
        log.warning("account check inconclusive, continuing: %s", exc)
    else:
        log.info("account check passed")
