"""Any server that speaks the OpenAI chat-completions shape.

One adapter covers Ollama, LM Studio, vLLM and llama.cpp, so trying Qwen, DeepSeek or an LFM
against the same prompt is a configuration change rather than new code. Pointed at a loopback
address, nothing leaves the machine at all -- which is the honest answer for a mailbox.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from jobpilot.classify.backends import prompt
from jobpilot.classify.backends.anthropic import SECOND_PASS_BELOW, MissingCredentials
from jobpilot.classify.backends.http import post_json
from jobpilot.classify.triage import BACKEND_OPENAI_COMPAT, TriageRequest, TriageVerdict

if TYPE_CHECKING:
    from jobpilot.secrets import SecretStore
    from jobpilot.settings import Settings

MAX_TOKENS = 200


@dataclass
class OpenAICompatTriager:
    model: str
    base_url: str
    api_key: str | None = None  # local servers usually want none
    timeout: float = 20.0
    name: str = BACKEND_OPENAI_COMPAT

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
        )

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
        return prompt.parse(_text_of(answer), backend=f"{BACKEND_OPENAI_COMPAT}:{self.model}")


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
