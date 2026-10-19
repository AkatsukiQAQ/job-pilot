"""Anthropic Messages API as a triage backend.

Two passes at most. The first sends the subject alone, which settles most mail; only when the
model is unsure does the second add the preview line, because that is where the cost is. The
subject-only call is roughly sixty tokens.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from jobpilot.classify.backends import prompt
from jobpilot.classify.backends.http import post_json
from jobpilot.classify.triage import (
    BACKEND_ANTHROPIC,
    ConfigError,
    TriageRequest,
    TriageVerdict,
)

if TYPE_CHECKING:
    from jobpilot.secrets import SecretStore
    from jobpilot.settings import Settings

API_URL = "https://api.anthropic.com/v1/messages"
API_HOST = "api.anthropic.com"
API_VERSION = "2023-06-01"
MAX_TOKENS = 200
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
        return cls(model=model, api_key=key, timeout=float(settings.llm_timeout_seconds))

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
                "system": prompt.SYSTEM,
                "messages": [
                    {"role": "user", "content": prompt.user_message(request, with_body=with_body)}
                ],
            },
            headers={"x-api-key": self.api_key, "anthropic-version": API_VERSION},
            allowed_host=API_HOST,
            timeout=self.timeout,
        )
        return prompt.parse(_text_of(answer), backend=f"{BACKEND_ANTHROPIC}:{self.model}")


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
