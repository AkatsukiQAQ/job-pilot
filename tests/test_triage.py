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
from jobpilot.domain import (
    Campaign,
    CampaignCreate,
    CampaignKind,
    ClassifyMethod,
    EmailCategory,
    MailState,
    Outcome,
    ReviewReason,
)
from jobpilot.services import pipeline
from jobpilot.settings import Settings
from jobpilot.store.repo import (
    CampaignRepo,
    ClassificationRepo,
    EmailAccountRepo,
    EmailRepo,
    LlmCallRepo,
    RuleRepo,
)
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
    fake = FakeTriager(verdict=TriageVerdict(EmailCategory.RESULT, 0.99, backend="fake"))
    create, _ = pipeline.classify_message(rs, settled(conn), triage=fake)
    assert fake.seen == []
    assert create.category is EmailCategory.APPLIED
    assert create.method is ClassifyMethod.RULE


def test_what_the_rules_cannot_settle_is_handed_over(conn: sqlite3.Connection, rs) -> None:
    fake = FakeTriager(
        verdict=TriageVerdict(EmailCategory.RESULT, 0.95, reason="not advancing", backend="m")
    )
    create, _ = pipeline.classify_message(rs, unsettled(conn), triage=fake)
    assert len(fake.seen) == 1
    assert create.category is EmailCategory.RESULT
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
        verdict=TriageVerdict(EmailCategory.RESULT, 0.9, company="Nimbus Labs", backend="m")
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
    good = prompt.parse(
        'here you go {"category": "result", "outcome": "fail", "confidence": 0.8}', backend="b"
    )
    assert good is not None and good.category is EmailCategory.RESULT
    assert good.outcome is Outcome.FAIL
    assert good.backend == "b"
    for bad in ("", "not json", '{"category": "made_up"}', '{"confidence": 1}', "[]"):
        assert prompt.parse(bad, backend="b") is None
    clamped = prompt.parse('{"category": "result", "confidence": 7}', backend="b")
    assert clamped is not None and clamped.confidence == 1.0


def test_detail_fields_are_closed_sets_too() -> None:
    """A value the model invented is "did not say", never coerced into the nearest real one."""
    verdict = prompt.parse(
        '{"category": "interview", "confidence": 0.9, "kind": "vibe_check", "state": "set",'
        ' "outcome": "fail", "when": "2026-09-20T14:00:00+09:00"}',
        backend="b",
    )
    assert verdict is not None
    assert verdict.step_kind is None  # invented
    assert verdict.mail_state is MailState.SET
    assert verdict.outcome is None  # only a result carries an outcome
    assert verdict.when == "2026-09-20T14:00:00+09:00"


# ---------------------------------------------------------------------------- what it cost


@dataclass
class SpendingTriager(FakeTriager):
    """A backend that reports usage, the way the real two have to."""

    spent: list[triage_port.CallUsage] = field(default_factory=list)

    def drain_usage(self) -> list[triage_port.CallUsage]:
        out = list(self.spent)
        self.spent.clear()
        return out


def _campaign(conn: sqlite3.Connection) -> Campaign:
    return CampaignRepo(conn).add(
        CampaignCreate(name="Cycle A", kind=CampaignKind.NEWGRAD, region_pack="japan")
    )


def _calls(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    conn.row_factory = sqlite3.Row
    return list(conn.execute("SELECT * FROM llm_call_log ORDER BY id"))


def test_every_backend_call_is_billed_to_the_message(conn: sqlite3.Connection, rs) -> None:
    """Two passes are two rows: the log counts requests, not opinions."""
    fake = SpendingTriager(
        verdict=TriageVerdict(EmailCategory.RESULT, 0.95, backend="anthropic:m"),
        spent=[
            triage_port.CallUsage("anthropic:m", "anthropic", input_tokens=60, output_tokens=12),
            triage_port.CallUsage("anthropic:m", "anthropic", input_tokens=310, output_tokens=20),
        ],
    )
    message = unsettled(conn)
    pipeline.process_message(conn, rs=rs, message=message, campaign=_campaign(conn), triage=fake)

    rows = _calls(conn)
    assert [r["input_tokens"] for r in rows] == [60, 310]
    assert [r["output_tokens"] for r in rows] == [12, 20]
    assert {r["msg_id"] for r in rows} == {message.msg_id}
    assert {r["purpose"] for r in rows} == {pipeline.LLM_PURPOSE_CLASSIFY}
    assert {r["prompt_version"] for r in rows} == {triage_port.PROMPT_VERSION}
    # No rate configured: the tokens are still the truth, the money is honestly blank.
    assert [r["cost_usd"] for r in rows] == [None, None]
    assert {r["price_source"] for r in rows} == {triage_port.PRICE_SOURCE_UNKNOWN}
    assert LlmCallRepo(conn).summary() == (2, 0.0, 2)


def test_a_rolled_back_classification_still_owes_the_money(conn: sqlite3.Connection, rs) -> None:
    """The call left the machine before the transaction opened; a failure here is not a refund."""
    fake = SpendingTriager(
        verdict=TriageVerdict(EmailCategory.RESULT, 0.95, backend="anthropic:m"),
        spent=[triage_port.CallUsage("anthropic:m", "anthropic", input_tokens=60)],
    )
    message = unsettled(conn)
    campaign = _campaign(conn)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            pipeline.ClassificationRepo, "upsert", _raise, raising=True
        )  # any write going wrong, mid-transaction
        with pytest.raises(RuntimeError):
            pipeline.process_message(conn, rs=rs, message=message, campaign=campaign, triage=fake)
    assert len(_calls(conn)) == 1


def _raise(*_args: object, **_kwargs: object) -> None:
    raise RuntimeError("the write failed")


def test_a_backend_that_reports_nothing_logs_nothing(conn: sqlite3.Connection, rs) -> None:
    """The rules tier, a local stub and every test fake: no usage, no rows, no crash."""
    fake = FakeTriager(verdict=TriageVerdict(EmailCategory.RESULT, 0.95, backend="fake"))
    pipeline.process_message(
        conn, rs=rs, message=unsettled(conn), campaign=_campaign(conn), triage=fake
    )
    assert _calls(conn) == []


def test_a_configured_rate_turns_tokens_into_money() -> None:
    cost, source = triage_port.price(1_000_000, 500_000, input_per_mtok=0.80, output_per_mtok=4.00)
    assert (cost, source) == ("2.800000", triage_port.PRICE_SOURCE_CONFIG)


def test_half_a_rate_is_no_rate() -> None:
    """Pricing the input and not the output would report a bill that is quietly too small."""
    assert triage_port.price(100, 100, input_per_mtok=0.80, output_per_mtok=None) == (
        None,
        triage_port.PRICE_SOURCE_UNKNOWN,
    )


def test_the_anthropic_backend_reads_the_usage_the_api_returns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from jobpilot.classify.backends import anthropic as backend

    reply = {
        "content": [{"type": "text", "text": '{"related": false, "category": "other"}'}],
        "usage": {"input_tokens": 64, "output_tokens": 9},
    }
    monkeypatch.setattr(backend, "post_json", lambda *a, **k: reply)
    triager = backend.AnthropicTriager(
        model="m", api_key="k", price_input_per_mtok=1.0, price_output_per_mtok=5.0
    )
    triager.triage(TriageRequest(subject="hello"))

    spent = triager.drain_usage()
    assert [(u.input_tokens, u.output_tokens) for u in spent] == [(64, 9)]
    assert spent[0].cost_usd == "0.000109"  # 64/1e6 * 1 + 9/1e6 * 5
    assert spent[0].price_source == triage_port.PRICE_SOURCE_CONFIG
    assert triager.drain_usage() == []  # draining empties the tally


def test_a_call_that_never_came_back_is_still_a_call(monkeypatch: pytest.MonkeyPatch) -> None:
    from jobpilot.classify.backends import anthropic as backend

    monkeypatch.setattr(backend, "post_json", lambda *a, **k: None)
    triager = backend.AnthropicTriager(model="m", api_key="k")
    assert triager.triage(TriageRequest(subject="hello", snippet="more")) is None
    spent = triager.drain_usage()
    assert [u.status for u in spent] == [triage_port.CALL_NO_REPLY] * 2
    assert all(u.input_tokens == 0 for u in spent)


def test_a_reply_cut_off_by_the_ceiling_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    """The failure that hid for 180 days: valid JSON up to where it stops, then nothing.

    The parser cannot tell this from an abstention, so the status has to -- otherwise the
    message is filed as the rules' `other`, which reads as "no bearing on a job hunt".
    """
    from jobpilot.classify.backends import anthropic as backend

    cut_off = {
        "content": [{"type": "text", "text": '{"category": "'}],
        "stop_reason": "max_tokens",
        "usage": {"input_tokens": 667, "output_tokens": 200},
    }
    monkeypatch.setattr(backend, "post_json", lambda *a, **k: cut_off)
    triager = backend.AnthropicTriager(model="m", api_key="k")
    assert triager.triage(TriageRequest(subject="【Acme】締切が近づいてきました")) is None
    assert [u.status for u in triager.drain_usage()] == [triage_port.CALL_TRUNCATED]


def test_the_ceiling_leaves_room_for_a_thinking_model() -> None:
    """A finished verdict measured 247 output tokens; the old ceiling was 200."""
    from jobpilot.classify.backends import anthropic as backend

    assert backend.MAX_TOKENS >= 500


def test_a_paid_call_with_no_answer_reaches_a_human(conn: sqlite3.Connection, rs) -> None:
    """Spent and unanswered must not be filed as "unrelated" -- the whole bug in one test."""
    fake = SpendingTriager(
        verdict=None,  # the reply was cut off, so nothing parsed
        spent=[
            triage_port.CallUsage(
                "anthropic:m",
                "anthropic",
                input_tokens=667,
                output_tokens=200,
                status=triage_port.CALL_TRUNCATED,
            )
        ],
    )
    message = unsettled(conn)
    pipeline.process_message(conn, rs=rs, message=message, campaign=_campaign(conn), triage=fake)

    row = ClassificationRepo(conn).get(message.msg_id)
    assert row is not None
    assert row.needs_review is True
    assert row.review_reason is ReviewReason.LLM_ERROR
    assert [r.msg_id for r in ClassificationRepo(conn).list_needs_review()] == [message.msg_id]


def test_an_answered_call_is_not_treated_as_a_failure(conn: sqlite3.Connection, rs) -> None:
    """A first pass cut off and a second that answered is a success; the verdict stands."""
    fake = SpendingTriager(
        verdict=TriageVerdict(EmailCategory.RESULT, 0.95, backend="anthropic:m"),
        spent=[
            triage_port.CallUsage("anthropic:m", "anthropic", status=triage_port.CALL_TRUNCATED),
            triage_port.CallUsage("anthropic:m", "anthropic", status=triage_port.CALL_OK),
        ],
    )
    message = unsettled(conn)
    pipeline.process_message(conn, rs=rs, message=message, campaign=_campaign(conn), triage=fake)

    row = ClassificationRepo(conn).get(message.msg_id)
    assert row is not None and row.category is EmailCategory.RESULT
    assert row.review_reason is not ReviewReason.LLM_ERROR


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
