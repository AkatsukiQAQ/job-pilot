"""Any server that speaks the OpenAI chat-completions shape.

One adapter covers Ollama, LM Studio, vLLM and llama.cpp, so trying Qwen, DeepSeek or an LFM
against the same prompt is a configuration change rather than new code. Pointed at a loopback
address, nothing leaves the machine at all -- which is the honest answer for a mailbox.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from jobpilot.classify.backends import prompt
from jobpilot.classify.backends.anthropic import SECOND_PASS_BELOW, MissingCredentials
from jobpilot.classify.backends.http import post_json
from jobpilot.classify.triage import (
    BACKEND_OPENAI_COMPAT,
    CALL_NO_REPLY,
    CALL_OK,
    CALL_TRUNCATED,
    CallUsage,
    TriageRequest,
    TriageVerdict,
    price,
)

if TYPE_CHECKING:
    from jobpilot.secrets import SecretStore
    from jobpilot.settings import Settings

# Same ceiling as the Anthropic backend, for the same reason: a reasoning model's own tokens
# count against it, and a reply cut off mid-JSON is indistinguishable from an abstention.
MAX_TOKENS = 1000


@dataclass
class OpenAICompatTriager:
    model: str
    base_url: str
    api_key: str | None = None  # local servers usually want none
    timeout: float = 20.0
    name: str = BACKEND_OPENAI_COMPAT
    # A local server costs nothing, so these stay unset there and the log says so.
    price_input_per_mtok: float | None = None
    price_output_per_mtok: float | None = None
    _usage: list[CallUsage] = field(default_factory=list, repr=False)

    @classmethod
    def from_settings(
        cls, settings: Settings, secrets: SecretStore | None = None
    ) -> OpenAICompatTriager:
        model = (settings.classifier_model or "").split(":", 1)[-1].strip()
        base = (settings.llm_base_url or "").rstrip("/")
        if not model or not base:
            raise MissingCredentials(
                "set JOBPILOT_CLASSIFIER_MODEL=openai_compat:<model-id> and"
                " JOBPILOT_LLM_BASE_URL=<http://host:port/v1>"
            )
        key = secrets.get("openai_api_key") if secrets is not None else None
        return cls(
            model=model,
            base_url=base,
            api_key=key,
            timeout=float(settings.llm_timeout_seconds),
            price_input_per_mtok=settings.llm_price_input_per_mtok,
            price_output_per_mtok=settings.llm_price_output_per_mtok,
        )

    def drain_usage(self) -> list[CallUsage]:
        out = list(self._usage)
        self._usage.clear()
        return out

    @property
    def host(self) -> str:
        return (urlparse(self.base_url).hostname or "").casefold()

    def triage(self, request: TriageRequest) -> TriageVerdict | None:
        verdict = self._ask(request, with_body=False)
        if verdict is not None and verdict.confidence >= SECOND_PASS_BELOW:
            return verdict
        if not (request.snippet or request.body):
            return verdict
        return self._ask(request, with_body=True) or verdict

    def _ask(self, request: TriageRequest, *, with_body: bool) -> TriageVerdict | None:
        headers = {"authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        answer = post_json(
            f"{self.base_url}/chat/completions",
            {
                "model": self.model,
                "max_tokens": MAX_TOKENS,
                "temperature": 0,
                "messages": [
                    {"role": "system", "content": prompt.SYSTEM},
                    {
                        "role": "user",
                        "content": prompt.user_message(request, with_body=with_body),
                    },
                ],
            },
            headers=headers,
            allowed_host=self.host,
            timeout=self.timeout,
        )
        self._usage.append(self._spent(answer))
        return prompt.parse(_text_of(answer), backend=f"{BACKEND_OPENAI_COMPAT}:{self.model}")

    def _spent(self, answer: dict[str, Any] | None) -> CallUsage:
        usage = (answer or {}).get("usage")
        usage = usage if isinstance(usage, dict) else {}
        input_tokens = _int(usage, "prompt_tokens", "input_tokens")
        output_tokens = _int(usage, "completion_tokens", "output_tokens")
        cost, source = price(
            input_tokens,
            output_tokens,
            input_per_mtok=self.price_input_per_mtok,
            output_per_mtok=self.price_output_per_mtok,
        )
        return CallUsage(
            model=f"{BACKEND_OPENAI_COMPAT}:{self.model}",
            provider=BACKEND_OPENAI_COMPAT,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=cost,
            price_source=source,
            status=_status_of(answer),
        )


def _status_of(answer: dict[str, Any] | None) -> str:
    """OpenAI's spelling of the same three outcomes: `length` is Anthropic's `max_tokens`."""
    if not answer:
        return CALL_NO_REPLY
    choices = answer.get("choices")
    first = choices[0] if isinstance(choices, list) and choices else {}
    if isinstance(first, dict) and first.get("finish_reason") == "length":
        return CALL_TRUNCATED
    return CALL_OK


def _int(usage: dict[str, Any], *names: str) -> int:
    for name in names:
        value = usage.get(name)
        if isinstance(value, int):
            return value
    return 0


def _text_of(answer: dict[str, Any] | None) -> str:
    if not answer:
        return ""
    choices = answer.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    first = choices[0]
    message = first.get("message") if isinstance(first, dict) else None
    content = message.get("content") if isinstance(message, dict) else None
    return str(content or "")


__all__ = ["OpenAICompatTriager"]
