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
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from jobpilot.domain import EmailCategory

if TYPE_CHECKING:
    from jobpilot.secrets import SecretStore
    from jobpilot.settings import Settings

# Bumped whenever the prompt changes; stored per row so a later pass can tell which wording
# produced a verdict (email_classification.prompt_version).
PROMPT_VERSION = "triage-1"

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


@runtime_checkable
class Triager(Protocol):
    """A second opinion. Returning None means "no opinion", and the rules' answer stands."""

    name: str

    def triage(self, request: TriageRequest) -> TriageVerdict | None: ...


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
    "CONFIG_ERROR_CODE",
    "PROMPT_VERSION",
    "ConfigError",
    "TriageRequest",
    "TriageVerdict",
    "Triager",
    "from_settings",
]
