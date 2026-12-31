from __future__ import annotations

import json

import pytest

from jobpilot.connectors.gmail.auth import (
    ALLOWED_SCOPES,
    CALENDAR_SCOPES,
    GMAIL_SCOPES,
    REQUESTED_SCOPES,
    ScopeViolation,
    get_checked_scopes,
    get_credentials,
    get_token_ref,
)
from jobpilot.secrets import EnvStore
from tests.fakes.gmail import SCOPES, make_credentials


def test_scope_constants_snapshot() -> None:
    assert (
        frozenset(
            {
                "https://www.googleapis.com/auth/gmail.readonly",
                "https://www.googleapis.com/auth/calendar.events.readonly",
            }
        )
        == ALLOWED_SCOPES
    )
    assert set(REQUESTED_SCOPES) == ALLOWED_SCOPES
    assert all("readonly" in s for s in ALLOWED_SCOPES)


def test_each_source_asks_for_its_own_scope_and_nothing_else() -> None:
    """Decision D47: connecting the calendar must not hand over the mailbox, or the reverse."""
    assert set(GMAIL_SCOPES) | set(CALENDAR_SCOPES) == ALLOWED_SCOPES
    assert not set(GMAIL_SCOPES) & set(CALENDAR_SCOPES)


def test_exact_grant_passes() -> None:
    assert get_checked_scopes(make_credentials(), require=ALLOWED_SCOPES) == ALLOWED_SCOPES


def test_extra_scope_is_rejected_even_when_nothing_is_required() -> None:
    creds = make_credentials(granted=[*SCOPES, "https://www.googleapis.com/auth/gmail.modify"])
    with pytest.raises(ScopeViolation, match="non-read-only"):
        get_checked_scopes(creds)


def test_partial_grant_rejected_at_consent_but_tolerated_on_reload() -> None:
    creds = make_credentials(granted=[SCOPES[0]])
    with pytest.raises(ScopeViolation, match="missing"):
        get_checked_scopes(creds, require=ALLOWED_SCOPES)
    assert get_checked_scopes(creds) == frozenset({SCOPES[0]})


def test_a_mailbox_grant_is_enough_for_the_mailbox() -> None:
    """A grant that covers only what its own source asked for is complete, not partial."""
    creds = make_credentials(granted=list(GMAIL_SCOPES))
    assert get_checked_scopes(creds, require=GMAIL_SCOPES) == frozenset(GMAIL_SCOPES)
    with pytest.raises(ScopeViolation, match="missing"):
        get_checked_scopes(creds, require=CALENDAR_SCOPES)


def test_token_ref_hides_the_address_and_is_stable() -> None:
    ref = get_token_ref("Mailbox@Example.com ")
    assert ref == get_token_ref("mailbox@example.com")
    assert ref.startswith("acct-") and len(ref) == len("acct-") + 16
    assert "example" not in ref


def test_stored_json_with_extra_scope_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    info = {
        "refresh_token": "1//r",
        "client_id": "cid",
        "client_secret": "cs",
        "scopes": [*SCOPES, "https://www.googleapis.com/auth/gmail.send"],
    }
    monkeypatch.setenv("JOBPILOT_SECRET_GOOGLE_TOKEN__ACCT-X", json.dumps(info))
    with pytest.raises(ScopeViolation):
        get_credentials(EnvStore(), "acct-x")
