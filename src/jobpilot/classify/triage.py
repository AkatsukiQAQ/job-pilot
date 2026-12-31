"""Second opinion on what a message means, from whichever backend is configured.

The split this module exists to draw: **rules are good at identity, bad at meaning**. An address
either ends in ``@snar.jp`` or it does not, a thread id either matches or it does not -- no
language is involved, and a regex is exactly right. Which stage a message announces is the
opposite kind of question: two spellings of "selection result" that differ by one particle
mean the same thing to a reader and nothing to a pattern, and a phrase table will always be
one wording behind.

So the phrase table stays as the fast path for the handful of unmistakable markers, and anything
it cannot settle is offered to a triager. A triager only ever *proposes*: it answers which stage
and, when the resolver could not name the sender's employer, which company the message is about.
It never writes a company row and never opens an application (decisions D39/D40) -- those stay
with the user, so a wrong guess costs one line in the review queue and nothing else.

Backends are injected, not imported: ``classify_message`` takes a ``Triager`` and defaults to
None, which keeps it pure and offline. ``from_settings`` is the only place that knows which
implementation the configuration asks for.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from jobpilot.domain import EmailCategory, MailState, Outcome, StepKind

if TYPE_CHECKING:
    from jobpilot.secrets import SecretStore
    from jobpilot.settings import Settings

# Bumped whenever the prompt changes; stored per row so a later pass can tell which wording
# produced a verdict (email_classification.prompt_version).
PROMPT_VERSION = "triage-2"  # 0004: six categories plus kind, state, outcome, when

BACKEND_RULES = "rules"
BACKEND_ANTHROPIC = "anthropic"
BACKEND_OPENAI_COMPAT = "openai_compat"

# The stable name the UI translates for every "this configuration cannot be honoured" failure.
CONFIG_ERROR_CODE = "triage_config_invalid"


class ConfigError(ValueError):
    """The triage settings ask for something that cannot be built.

    A ValueError, so callers that already handle bad configuration keep working. ``code`` is
    what the web UI translates; the message says which setting is wrong and is shown with it,
    because a misconfigured triager otherwise fails a whole sync with nothing to act on.
    """

    code = CONFIG_ERROR_CODE


@dataclass(frozen=True)
class TriageRequest:
    """What a backend is allowed to see.

    The scrubbed columns, never the raw ones: a recruiter's name, address and phone number say
    nothing about which stage a message announces, so they do not leave the machine. Links are
    left out for the same reason in reverse -- meeting and portal URLs are already extracted
    deterministically by the URL rules, so sending them would spend privacy for no accuracy.
    """

    subject: str
    snippet: str = ""
    body: str | None = None
    from_domain: str | None = None
    language: str | None = None


@dataclass(frozen=True)
class TriageVerdict:
    category: EmailCategory
    confidence: float
    company: str | None = None  # a proposal for the review queue, never written as-is
    reason: str = ""  # one line, shown next to the proposal
    backend: str = ""  # which implementation answered, for email_classification.model
    # The detail fields, when the model could tell. Null is "it did not say", not a default.
    step_kind: StepKind | None = None
    mail_state: MailState | None = None
    outcome: Outcome | None = None
    when: str | None = None  # ISO timestamp of the meeting or the deadline, as the model read it


PRICE_SOURCE_CONFIG = "config"
PRICE_SOURCE_UNKNOWN = "unknown"

# llm_call_log.status. A call that was paid for but produced no usable answer is not the same
# thing as a backend with no opinion, and the difference decides whether the message is filed or
# handed to a human: the 200-token ceiling used to cut the reply off mid-JSON, which read exactly
# like "no opinion" and filed 180 days of mail as unrelated. Spent and unanswered is now its own
# outcome, and the pipeline sends it to the queue.
CALL_OK = "ok"
CALL_TRUNCATED = "truncated"  # stop_reason=max_tokens: the ceiling, not the model, ended it
CALL_NO_REPLY = "no_reply"  # nothing came back at all (timeout, transport error, bad JSON)
FAILED_CALL_STATUSES: frozenset[str] = frozenset({CALL_TRUNCATED, CALL_NO_REPLY})


@dataclass(frozen=True)
class CallUsage:
    """What one call to a backend spent, as the provider reported it.

    One per HTTP request, not one per verdict: the two-pass policy is two requests, and a reply
    that never parsed still spent its tokens. Logging only the useful calls would understate the
    bill, which is the one thing this record exists to prevent.

    ``cost_usd`` is a string so the stored number is the one that was computed, not a float the
    next reader has to re-round; it is None when no price was configured, because a made-up rate
    is worse than an honest blank (``price_source`` then says ``unknown``).
    """

    model: str  # 'provider:model-id', as configured
    provider: str
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    requests: int = 1
    cost_usd: str | None = None
    price_source: str = PRICE_SOURCE_UNKNOWN
    status: str = "ok"  # 'ok' | the exception class name | 'no_reply'


@runtime_checkable
class Triager(Protocol):
    """A second opinion. Returning None means "no opinion", and the rules' answer stands."""

    name: str

    def triage(self, request: TriageRequest) -> TriageVerdict | None: ...


def price(
    input_tokens: int,
    output_tokens: int,
    *,
    input_per_mtok: float | None,
    output_per_mtok: float | None,
) -> tuple[str | None, str]:
    """What those tokens cost, and where the rate came from.

    Both rates or neither: pricing the input at a real rate and the output at zero reads as a
    bill that is simply wrong, while a blank one reads as "nobody told us", which is true and
    is what ``LlmCallRepo.summary`` counts. Decimal, because a cost report that re-rounds on
    every read eventually disagrees with itself.

    Cache tokens are not priced here. The triager sends no ``cache_control``, so they are always
    zero; a backend that starts caching has to bring its own multipliers with it.
    """
    if input_per_mtok is None or output_per_mtok is None:
        return None, PRICE_SOURCE_UNKNOWN
    cost = (
        Decimal(input_tokens) * Decimal(str(input_per_mtok))
        + Decimal(output_tokens) * Decimal(str(output_per_mtok))
    ) / Decimal(1_000_000)
    return f"{cost:.6f}", PRICE_SOURCE_CONFIG


def drain_usage(triager: Triager | None) -> list[CallUsage]:
    """Take what a backend has spent since it was last drained, and reset its tally.

    Pulled by the caller that owns the database rather than pushed by the backend, so the
    network half stays free of storage and a backend that reports nothing (a local stub, a test
    fake) simply yields an empty list instead of needing to know about the log at all.
    """
    drain = getattr(triager, "drain_usage", None)
    if not callable(drain):
        return []
    spent: object = drain()
    return [u for u in spent if isinstance(u, CallUsage)] if isinstance(spent, list) else []


def from_settings(settings: Settings, secrets: SecretStore | None = None) -> Triager | None:
    """The configured triager, or None when the rules are to answer alone.

    Import of a backend is deferred to the branch that needs it, so a build with no LLM
    configured never imports the network code at all.
    """
    choice = (settings.triage or BACKEND_RULES).strip().casefold()
    if choice in {"", BACKEND_RULES, "none", "off"}:
        return None
    if choice in {BACKEND_ANTHROPIC, "llm"}:
        from jobpilot.classify.backends.anthropic import AnthropicTriager

        return AnthropicTriager.from_settings(settings, secrets)
    if choice == BACKEND_OPENAI_COMPAT:
        from jobpilot.classify.backends.openai_compat import OpenAICompatTriager

        return OpenAICompatTriager.from_settings(settings, secrets)
    raise ConfigError(
        f"JOBPILOT_TRIAGE={settings.triage!r} is not a backend name; use"
        f" {BACKEND_RULES}, {BACKEND_ANTHROPIC} or {BACKEND_OPENAI_COMPAT}"
        " (the model id goes in JOBPILOT_CLASSIFIER_MODEL)"
    )


__all__ = [
    "BACKEND_ANTHROPIC",
    "BACKEND_OPENAI_COMPAT",
    "BACKEND_RULES",
    "CALL_NO_REPLY",
    "CALL_OK",
    "CALL_TRUNCATED",
    "CONFIG_ERROR_CODE",
    "FAILED_CALL_STATUSES",
    "PRICE_SOURCE_CONFIG",
    "PRICE_SOURCE_UNKNOWN",
    "PROMPT_VERSION",
    "CallUsage",
    "ConfigError",
    "TriageRequest",
    "TriageVerdict",
    "Triager",
    "drain_usage",
    "from_settings",
    "price",
]
