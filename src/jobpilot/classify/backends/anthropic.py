"""Anthropic Messages API as a triage backend.

Two passes at most. The first sends the subject alone, which settles most mail; only when the
model is unsure does the second add the preview line, because that is where the cost is. The
subject-only call is roughly sixty tokens.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from jobpilot.classify.backends import prompt
from jobpilot.classify.backends.http import post_json
from jobpilot.classify.triage import (
    BACKEND_ANTHROPIC,
    CALL_NO_REPLY,
    CALL_OK,
    CALL_TRUNCATED,
    CallUsage,
    ConfigError,
    TriageRequest,
    TriageVerdict,
    price,
)

if TYPE_CHECKING:
    from jobpilot.secrets import SecretStore
    from jobpilot.settings import Settings

API_URL = "https://api.anthropic.com/v1/messages"
API_HOST = "api.anthropic.com"
API_VERSION = "2023-06-01"
# Thinking is on by default on the current Haiku, and thinking tokens count against this ceiling.
# At 200 the reply was cut off mid-JSON on every slightly long subject -- measured 247 output
# tokens on an ordinary Japanese deadline notice -- and an unparsable reply reads as "no opinion",
# so the message was filed as unrelated and never shown to anyone. The ceiling is a backstop
# against a runaway reply, not a budget: a finished verdict costs a quarter of it.
MAX_TOKENS = 1000
# Classification is the workload effort was made for: one short label, no deliberation worth
# paying for. Measured on the same notice, 'low' returned the identical verdict.
EFFORT = "low"
# Below this the subject was not enough and the preview line is worth another call.
SECOND_PASS_BELOW = 0.6


class MissingCredentials(ConfigError):
    """JOBPILOT_TRIAGE asks for this backend but the model or the key is not configured."""


@dataclass
class AnthropicTriager:
    model: str
    api_key: str
    timeout: float = 20.0
    name: str = BACKEND_ANTHROPIC
    price_input_per_mtok: float | None = None
    price_output_per_mtok: float | None = None
    # Every call since the last drain. The caller that owns the database empties it; see
    # jobpilot.classify.triage.drain_usage for why the backend does not write the log itself.
    _usage: list[CallUsage] = field(default_factory=list, repr=False)

    @classmethod
    def from_settings(
        cls, settings: Settings, secrets: SecretStore | None = None
    ) -> AnthropicTriager:
        model = (settings.classifier_model or "").split(":", 1)[-1].strip()
        key = secrets.get("anthropic_api_key") if secrets is not None else None
        if not model or not key:
            raise MissingCredentials(
                "set JOBPILOT_CLASSIFIER_MODEL=anthropic:<model-id> and store a key with"
                " `jobpilot secrets set anthropic_api_key`"
            )
        return cls(
            model=model,
            api_key=key,
            timeout=float(settings.llm_timeout_seconds),
            price_input_per_mtok=settings.llm_price_input_per_mtok,
            price_output_per_mtok=settings.llm_price_output_per_mtok,
        )

    def drain_usage(self) -> list[CallUsage]:
        out = list(self._usage)
        self._usage.clear()
        return out

    def triage(self, request: TriageRequest) -> TriageVerdict | None:
        verdict = self._ask(request, with_body=False)
        if verdict is not None and verdict.confidence >= SECOND_PASS_BELOW:
            return verdict
        if not (request.snippet or request.body):
            return verdict
        return self._ask(request, with_body=True) or verdict

    def _ask(self, request: TriageRequest, *, with_body: bool) -> TriageVerdict | None:
        answer = post_json(
            API_URL,
            {
                "model": self.model,
                "max_tokens": MAX_TOKENS,
                "output_config": {"effort": EFFORT},
                "system": prompt.SYSTEM,
                "messages": [
                    {"role": "user", "content": prompt.user_message(request, with_body=with_body)}
                ],
            },
            headers={"x-api-key": self.api_key, "anthropic-version": API_VERSION},
            allowed_host=API_HOST,
            timeout=self.timeout,
        )
        self._usage.append(self._spent(answer))
        return prompt.parse(_text_of(answer), backend=f"{BACKEND_ANTHROPIC}:{self.model}")

    def _spent(self, answer: dict[str, Any] | None) -> CallUsage:
        """The tokens one request reported. A request that came back empty still counts as one."""
        usage = (answer or {}).get("usage")
        usage = usage if isinstance(usage, dict) else {}
        input_tokens = _int(usage, "input_tokens")
        output_tokens = _int(usage, "output_tokens")
        cost, source = price(
            input_tokens,
            output_tokens,
            input_per_mtok=self.price_input_per_mtok,
            output_per_mtok=self.price_output_per_mtok,
        )
        return CallUsage(
            model=f"{BACKEND_ANTHROPIC}:{self.model}",
            provider=BACKEND_ANTHROPIC,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_tokens=_int(usage, "cache_read_input_tokens"),
            cache_write_tokens=_int(usage, "cache_creation_input_tokens"),
            cost_usd=cost,
            price_source=source,
            status=_status_of(answer),
        )


def _status_of(answer: dict[str, Any] | None) -> str:
    """Why this call ended, in the terms llm_call_log records.

    ``max_tokens`` is called out because its failure is silent: the reply is well-formed JSON
    right up to where it stops, so the parser returns None and the caller cannot tell a cut-off
    answer from an abstention unless the status says so.
    """
    if not answer:
        return CALL_NO_REPLY
    if answer.get("stop_reason") == "max_tokens":
        return CALL_TRUNCATED
    return CALL_OK


def _int(usage: dict[str, Any], name: str) -> int:
    value = usage.get(name)
    return value if isinstance(value, int) else 0


def _text_of(answer: dict[str, Any] | None) -> str:
    """The text blocks of a Messages reply, concatenated; '' when the shape is unexpected."""
    if not answer:
        return ""
    blocks = answer.get("content")
    if not isinstance(blocks, list):
        return ""
    return "".join(
        str(b.get("text", "")) for b in blocks if isinstance(b, dict) and b.get("type") == "text"
    )


__all__ = ["API_HOST", "API_URL", "AnthropicTriager", "MissingCredentials"]
