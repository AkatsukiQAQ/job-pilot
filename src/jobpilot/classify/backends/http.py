"""The one place a triage backend is allowed to leave the machine.

Every provider call goes through ``post_json``, so the egress boundary is a single function to
read and a single function to test. Two rules it enforces:

* the destination host must be the one the configuration named. A bug or a prompt-injected
  model reply can never turn a classification call into a request to Gmail, LinkedIn or a job
  board -- those hosts are refused outright, and so is anything that is not the configured one.
* nothing is retried. A triager is a second opinion; when it is slow or down the caller keeps
  the rules' answer, which is always available.

Standard library on purpose (decision D47): this is one POST with a JSON body and a timeout,
and a new runtime dependency would have to earn its place in the read-only story.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import urlparse

# Hosts this transport must never reach, whatever the configuration says. The read-only
# guarantee is about writes, and this is about egress, but the same names appear in both.
FORBIDDEN_HOSTS: frozenset[str] = frozenset(
    {
        "gmail.googleapis.com",
        "www.googleapis.com",
        "oauth2.googleapis.com",
        "accounts.google.com",
        "www.linkedin.com",
        "linkedin.com",
        "api.linkedin.com",
        "www.indeed.com",
        "indeed.com",
        "myworkdayjobs.com",
    }
)


LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})


class EgressRefused(RuntimeError):
    """The call was aimed somewhere a triage backend may not go."""


def check_host(url: str, *, allowed_host: str) -> str:
    """Return the host, having refused anything but the configured destination."""
    host = (urlparse(url).hostname or "").casefold()
    if not host:
        raise EgressRefused(f"no host in {url!r}")
    if host in FORBIDDEN_HOSTS or any(host.endswith(f".{f}") for f in FORBIDDEN_HOSTS):
        raise EgressRefused(f"{host} is never a triage destination")
    if host != allowed_host.casefold():
        raise EgressRefused(f"{host} is not the configured host {allowed_host!r}")
    return host


def post_json(
    url: str,
    payload: dict[str, Any],
    *,
    headers: dict[str, str],
    allowed_host: str,
    timeout: float,
) -> dict[str, Any] | None:
    """POST one JSON body and read one JSON reply. None on any failure at all."""
    check_host(url, allowed_host=allowed_host)
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        headers={"content-type": "application/json", **headers},
        method="POST",
    )
    # Plain HTTP only to this machine: a local model server (Ollama, LM Studio, vLLM) speaks
    # http on loopback and nothing leaves the host. Anything else must be encrypted.
    if request.type != "https" and allowed_host.casefold() not in LOOPBACK_HOSTS:
        raise EgressRefused("triage calls to a remote host must use https")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            answer: Any = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError):
        return None
    return answer if isinstance(answer, dict) else None


__all__ = ["FORBIDDEN_HOSTS", "LOOPBACK_HOSTS", "EgressRefused", "check_host", "post_json"]
