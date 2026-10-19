"""The triage port: who gets asked, what they are told, and what their answer may change."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from jobpilot.classify import triage as triage_port
from jobpilot.classify.backends import prompt
from jobpilot.classify.backends.http import EgressRefused, check_host
from jobpilot.classify.rules import load_rules, rule_rows
from jobpilot.classify.triage import TriageRequest, TriageVerdict
from jobpilot.domain import ClassifyMethod, EmailCategory
from jobpilot.services import pipeline
from jobpilot.settings import Settings
from jobpilot.store.repo import EmailAccountRepo, EmailRepo, RuleRepo
from tests.fakes.mails import make_record


@pytest.fixture
def rs(conn: sqlite3.Connection, tmp_path: Path):
    compiled = load_rules("japan", tmp_path)
    RuleRepo(conn).sync(rule_rows(compiled))
    return compiled


@pytest.fixture(autouse=True)
def account(conn: sqlite3.Connection):
    return EmailAccountRepo(conn).add("me@example.com", token_ref="acct-test")


@dataclass
class FakeTriager:
    """Records what it was shown, answers whatever the test told it to."""

    verdict: TriageVerdict | None = None
    error: Exception | None = None
    seen: list[TriageRequest] = field(default_factory=list)
    name: str = "fake"

    def triage(self, request: TriageRequest) -> TriageVerdict | None:
        self.seen.append(request)
        if self.error is not None:
            raise self.error
        return self.verdict


def store(conn: sqlite3.Connection, **kwargs):
    record = make_record(**kwargs)
    msg_id, _ = EmailRepo(conn).upsert(record)
    stored = EmailRepo(conn).get(msg_id)
    assert stored is not None
    return stored


def unsettled(conn: sqlite3.Connection):
    """A message the rules have no opinion about: unknown sender, uninformative subject."""
    return store(
        conn,
        gmail_id="u1",
        from_addr="recruiting@nimbus.example",
        from_name="Nimbus",
        subject="Letter from Nimbus Tokyo",
        snippet="After careful consideration you will not be advancing to the next stage.",
    )


def settled(conn: sqlite3.Connection):
    """A message a verified sender rule and a phrase both agree on."""
    return store(
        conn,
        gmail_id="s1",
        from_addr="no-reply@us.greenhouse-mail.io",
        from_name="Acme",
        subject="Thank you for applying to Acme",
        body="Thanks for applying.",
    )


# ---------------------------------------------------------------------------- when it is asked


def test_a_confident_rule_is_never_second_guessed(conn: sqlite3.Connection, rs) -> None:
    fake = FakeTriager(verdict=TriageVerdict(EmailCategory.REJECTION, 0.99, backend="fake"))
    create, _ = pipeline.classify_message(rs, settled(conn), triage=fake)
    assert fake.seen == []
    assert create.category is EmailCategory.APPLICATION_ACK
    assert create.method is ClassifyMethod.RULE


def test_what_the_rules_cannot_settle_is_handed_over(conn: sqlite3.Connection, rs) -> None:
    fake = FakeTriager(
        verdict=TriageVerdict(EmailCategory.REJECTION, 0.95, reason="not advancing", backend="m")
    )
    create, _ = pipeline.classify_message(rs, unsettled(conn), triage=fake)
    assert len(fake.seen) == 1
    assert create.category is EmailCategory.REJECTION
    assert create.confidence == 0.95
    assert create.method is ClassifyMethod.LLM
    assert create.model == "m"
    assert create.prompt_version == triage_port.PROMPT_VERSION
    # The credited rule is cleared: rule_stat must not take the blame or the credit for this.
    assert create.rule_id is None


def test_no_backend_means_the_rules_stand(conn: sqlite3.Connection, rs) -> None:
    create, _ = pipeline.classify_message(rs, unsettled(conn))
    assert create.category is EmailCategory.OTHER
    assert create.method is ClassifyMethod.RULE


def test_an_abstention_leaves_the_rules_alone(conn: sqlite3.Connection, rs) -> None:
    fake = FakeTriager(verdict=None)
    create, _ = pipeline.classify_message(rs, unsettled(conn), triage=fake)
    assert fake.seen and create.category is EmailCategory.OTHER
    assert create.method is ClassifyMethod.RULE


def test_a_backend_that_throws_cannot_break_a_sync(conn: sqlite3.Connection, rs) -> None:
    """Being offline, rate-limited or misconfigured must cost the rules' answer, nothing more."""
    fake = FakeTriager(error=TimeoutError("no network"))
    create, _ = pipeline.classify_message(rs, unsettled(conn), triage=fake)
    assert create.category is EmailCategory.OTHER
    assert create.method is ClassifyMethod.RULE


# ---------------------------------------------------------------------------- what it is shown


def test_only_the_scrubbed_columns_leave_the_machine(conn: sqlite3.Connection, rs) -> None:
    """The raw subject and snippet stay home, whatever they contain.

    Scrubbing itself is tested in test_classify_pii; what matters here is that the request is
    built from the *_public columns, so a message whose raw text holds an address or a tracking
    URL cannot leak through this path.
    """
    record = make_record(
        "pii1",
        from_addr="hiring@nimbus.example",
        from_name="Nimbus",
        subject="Interview with jane.doe@nimbus.example",
        snippet="Call 03-1234-5678 or open https://nimbus.example/portal/abc123",
    )
    record.subject_public = "Interview with <EMAIL_1>"
    record.snippet_public = "Call <PHONE_1> or open <URL_1>"
    msg_id, _ = EmailRepo(conn).upsert(record)
    message = EmailRepo(conn).get(msg_id)
    assert message is not None

    fake = FakeTriager()
    pipeline.classify_message(rs, message, triage=fake)
    assert fake.seen
    sent = f"{fake.seen[0].subject} {fake.seen[0].snippet}"
    assert "jane.doe@nimbus.example" not in sent
    assert "03-1234-5678" not in sent
    assert "https://" not in sent
    assert sent == "Interview with <EMAIL_1> Call <PHONE_1> or open <URL_1>"
    # The domain is not PII and is what tells a model whether this is even recruiting mail.
    assert fake.seen[0].from_domain == "nimbus.example"


def test_the_model_may_propose_a_company_but_only_as_a_candidate(
    conn: sqlite3.Connection, rs
) -> None:
    fake = FakeTriager(
        verdict=TriageVerdict(EmailCategory.REJECTION, 0.9, company="Nimbus Labs", backend="m")
    )
    message = store(
        conn,
        gmail_id="prop1",
        from_addr="jane.doe@nimbus.example",
        from_name="Jane Doe",  # a person: the rules refuse to name a company from this
        subject="Letter from Nimbus",
        snippet="You will not be advancing.",
    )
    create, _ = pipeline.classify_message(rs, message, triage=fake)
    assert create.company == "Nimbus Labs"
    # Nothing is written anywhere by classify_message; the row is a proposal for the queue.
    assert conn.execute("SELECT COUNT(*) FROM company").fetchone()[0] == 0


# ---------------------------------------------------------------------------- the egress edge


def test_a_backend_may_only_reach_its_configured_host() -> None:
    assert check_host("https://api.anthropic.com/v1/messages", allowed_host="api.anthropic.com")
    for url in (
        "https://gmail.googleapis.com/v1/messages",
        "https://www.linkedin.com/x",
        "https://evil.example/v1/messages",
    ):
        with pytest.raises(EgressRefused):
            check_host(url, allowed_host="api.anthropic.com")


def test_the_prompt_asks_for_a_closed_set_of_stages() -> None:
    for name in prompt.CATEGORIES:
        EmailCategory(name)  # every stage the model may answer is a real category
    assert "json" in prompt.SYSTEM.casefold()


def test_parsing_survives_whatever_comes_back() -> None:
    good = prompt.parse('here you go {"stage": "rejection", "confidence": 0.8}', backend="b")
    assert good is not None and good.category is EmailCategory.REJECTION
    assert good.backend == "b"
    for bad in ("", "not json", '{"stage": "made_up"}', '{"confidence": 1}', "[]"):
        assert prompt.parse(bad, backend="b") is None
    clamped = prompt.parse('{"stage": "offer", "confidence": 7}', backend="b")
    assert clamped is not None and clamped.confidence == 1.0


# ---------------------------------------------------------------------------- the factory


def test_the_default_is_offline() -> None:
    assert triage_port.from_settings(Settings()) is None


def test_an_unknown_backend_is_refused() -> None:
    with pytest.raises(triage_port.ConfigError) as caught:
        triage_port.from_settings(Settings(triage="wishful-thinking"))
    # The two things the user needs: a code the UI can translate, and which setting took the
    # wrong value -- putting the model id in JOBPILOT_TRIAGE is the easy mistake.
    assert caught.value.code == triage_port.CONFIG_ERROR_CODE
    assert "JOBPILOT_TRIAGE" in str(caught.value)
    assert "JOBPILOT_CLASSIFIER_MODEL" in str(caught.value)


def test_a_backend_without_credentials_is_the_same_kind_of_failure() -> None:
    from jobpilot.classify.backends.anthropic import MissingCredentials

    with pytest.raises(MissingCredentials) as caught:
        triage_port.from_settings(Settings(triage="anthropic"))
    assert isinstance(caught.value, triage_port.ConfigError)
    assert caught.value.code == triage_port.CONFIG_ERROR_CODE
