"""A first guess for the labeller to react to.

One call per message, always with the whole whitelist (subject, sender domain, preview) -- which
is deliberately *not* what the production triager does. Its two-pass policy exists to save money
on a sync; here the only currency is the labeller's attention, so the strong model gets
everything it is allowed to see in one go. The prompt is the production prompt, unchanged, so a
proposal and a verdict are always answers to the same question.

Nothing new leaves the machine: the payload is the D43 whitelist, the transport is the same
``post_json`` chokepoint, and the destination is pinned to the provider the spec names.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from jobpilot.classify.backends import prompt
from jobpilot.classify.backends.anthropic import API_HOST, API_URL, API_VERSION
from jobpilot.classify.backends.http import post_json
from jobpilot.classify.triage import (
    BACKEND_ANTHROPIC,
    BACKEND_OPENAI_COMPAT,
    ConfigError,
    TriageRequest,
)
from jobpilot.evals.dataset import Proposal

DEFAULT_MODEL = f"{BACKEND_ANTHROPIC}:claude-opus-5-5"

# Deliberately not the triager's 200. On the models worth pre-labelling with, thinking is always
# on and is billed out of the same ceiling, so a cap tuned for a cheap one-line answer can be
# spent entirely on reasoning -- the reply then parses as nothing and the call is billed anyway.
# Output is billed per token actually produced, so a loose ceiling costs nothing when unused.
MAX_TOKENS = 1500


@dataclass(frozen=True)
class PrelabelResult:
    proposal: Proposal | None
    input_tokens: int = 0
    output_tokens: int = 0


def split_spec(spec: str) -> tuple[str, str]:
    """``'anthropic:claude-opus-5-5'`` -> ``('anthropic', 'claude-opus-5-5')``."""
    backend, _, model = spec.partition(":")
    backend = backend.strip().casefold()
    model = model.strip()
    if not model:
        raise ConfigError(f"{spec!r} must be '<backend>:<model-id>'")
    if backend not in {BACKEND_ANTHROPIC, BACKEND_OPENAI_COMPAT}:
        raise ConfigError(
            f"{backend!r} cannot pre-label; use {BACKEND_ANTHROPIC} or {BACKEND_OPENAI_COMPAT}"
        )
    return backend, model


def propose(
    spec: str,
    request: TriageRequest,
    *,
    api_key: str | None = None,
    base_url: str | None = None,
    timeout: float = 30.0,
) -> PrelabelResult:
    """Ask once. A failure is an empty proposal, never an exception: one unlabelled row is
    cheaper than losing a labelling session."""
    backend, model = split_spec(spec)
    # Rebuilt rather than passed through: ``with_body=True`` would forward a body if the caller
    # ever put one on the request, and the whitelist (D43) must hold whatever it is handed.
    whitelisted = TriageRequest(
        subject=request.subject,
        snippet=request.snippet,
        from_domain=request.from_domain,
        language=request.language,
    )
    message = prompt.user_message(whitelisted, with_body=True)
    if backend == BACKEND_ANTHROPIC:
        if not api_key:
            raise ConfigError("store a key with `jobpilot secrets set anthropic_api_key`")
        answer = post_json(
            API_URL,
            {
                "model": model,
                "max_tokens": MAX_TOKENS,
                "system": prompt.SYSTEM,
                "messages": [{"role": "user", "content": message}],
            },
            headers={"x-api-key": api_key, "anthropic-version": API_VERSION},
            allowed_host=API_HOST,
            timeout=timeout,
        )
        text = _anthropic_text(answer)
        usage = (answer or {}).get("usage") or {}
    else:
        if not base_url:
            raise ConfigError("set JOBPILOT_LLM_BASE_URL=<http://host:port/v1> to pre-label")
        base = base_url.rstrip("/")
        headers = {"authorization": f"Bearer {api_key}"} if api_key else {}
        answer = post_json(
            f"{base}/chat/completions",
            {
                "model": model,
                "max_tokens": MAX_TOKENS,
                "temperature": 0,
                "messages": [
                    {"role": "system", "content": prompt.SYSTEM},
                    {"role": "user", "content": message},
                ],
            },
            headers=headers,
            allowed_host=(urlparse(base).hostname or "").casefold(),
            timeout=timeout,
        )
        text = _openai_text(answer)
        usage = (answer or {}).get("usage") or {}

    verdict = prompt.parse(text, backend=f"{backend}:{model}")
    proposal = (
        None
        if verdict is None
        else Proposal(
            category=verdict.category.value,
            confidence=verdict.confidence,
            company=verdict.company,
            reason=verdict.reason,
            model=f"{backend}:{model}",
        )
    )
    return PrelabelResult(
        proposal=proposal,
        input_tokens=_int(usage, "input_tokens", "prompt_tokens"),
        output_tokens=_int(usage, "output_tokens", "completion_tokens"),
    )


def _int(usage: Any, *names: str) -> int:
    if not isinstance(usage, dict):
        return 0
    for name in names:
        value = usage.get(name)
        if isinstance(value, int):
            return value
    return 0


def _anthropic_text(answer: dict[str, Any] | None) -> str:
    blocks = (answer or {}).get("content")
    if not isinstance(blocks, list):
        return ""
    return "".join(
        str(b.get("text", "")) for b in blocks if isinstance(b, dict) and b.get("type") == "text"
    )


def _openai_text(answer: dict[str, Any] | None) -> str:
    choices = (answer or {}).get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    first = choices[0]
    message = first.get("message") if isinstance(first, dict) else None
    content = message.get("content") if isinstance(message, dict) else None
    return str(content or "")


__all__ = ["DEFAULT_MODEL", "PrelabelResult", "propose", "split_spec"]
