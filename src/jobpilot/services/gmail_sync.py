"""Drive one mailbox from the Gmail API into the database.

Sync is always something the user asked for -- the Sources page button or ``jobpilot sync`` --
so there is no loop, no scheduler and no background poller anywhere in the app (decision D36).
Each account keeps its own cursor in ``email_account.history_id`` and a run walks from that
cursor to now.

Every run has two phases, and the boundary between them is what makes a killed run harmless:

* **land** stores the message headers (and the body when the rules ask for it). Nothing is
  interpreted yet.
* **classify** walks the messages that have no classification and runs the pipeline over them.

A backfill of 180 days takes roughly twenty minutes, so it will be interrupted sooner or later.
Landing first means the interrupted run resumes from the database instead of from Gmail.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from typing import Any

from jobpilot.classify import phrases, pii
from jobpilot.classify.rules import RuleSet, load_rules, match_sender, rule_rows
from jobpilot.classify.triage import Triager
from jobpilot.connectors.gmail import auth as gmail_auth
from jobpilot.connectors.gmail import parse as gmail_parse
from jobpilot.connectors.gmail import sync as gmail_api
from jobpilot.connectors.gmail.readonly_http import (
    TRANSPORT_NAME,
    get_gmail_service,
    get_read_only_http,
)
from jobpilot.domain import Campaign, EmailAccount, EmailMessage, EmailMessageCreate
from jobpilot.secrets import SecretStore
from jobpilot.services import pipeline
from jobpilot.settings import Settings
from jobpilot.store.db import transaction
from jobpilot.store.repo import (
    CampaignRepo,
    EmailAccountRepo,
    EmailRepo,
    RuleRepo,
    SourceStateRepo,
)

# Gmail labels that never carry a selection process.
SKIP_LABELS: frozenset[str] = frozenset({"SPAM", "TRASH", "DRAFT"})
# Overlap when the history cursor has expired and the run falls back to a date query: Gmail's
# internalDate is the acceptance time, so a day of slack covers any clock skew.
RESYNC_OVERLAP_SECONDS = 86_400
# Gmail asked us to slow down: halve the budget and try the same message again. The first retry
# is immediate because halving the budget already throttles the next quota spend.
RATE_LIMIT_RETRIES = 3
RATE_LIMIT_BACKOFF_SECONDS = 5.0
MODE_BACKFILL = "backfill"
MODE_INCREMENTAL = "incremental"
MODE_RESYNC = "resync"
MODE_RECLASSIFY = "reclassify"
MODE_FULL = "full"


def source_key(account_id: int) -> str:
    return f"gmail:{account_id}"


@dataclass
class SyncProgress:
    """Live counters, shared by the CLI progress bar and the web job status."""

    phase: str = "starting"
    total: int = 0
    done: int = 0
    landed: int = 0
    classified: int = 0
    created_events: int = 0
    needs_review: int = 0
    errors: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "phase": self.phase,
            "total": self.total,
            "done": self.done,
            "landed": self.landed,
            "classified": self.classified,
            "created_events": self.created_events,
            "needs_review": self.needs_review,
            "errors": self.errors,
        }


ProgressHook = Callable[[SyncProgress], None]


@dataclass
class SyncOutcome:
    account_id: int
    email: str
    mode: str
    progress: SyncProgress = field(default_factory=SyncProgress)
    error: str | None = None
    # The same line that goes to source_state, for a caller that wants to show why.
    error_detail: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None


def get_service(store: SecretStore, account: EmailAccount) -> Any:
    """Gmail resource for one account over the read-only transport."""
    credentials = gmail_auth.fetch_fresh_credentials(store, account.token_ref)
    return get_gmail_service(get_read_only_http(credentials))


def register_account(
    conn: sqlite3.Connection,
    store: SecretStore,
    *,
    credentials: Any,
    email: str,
    label: str | None = None,
) -> EmailAccount:
    """Seal a fresh token and make sure the mailbox has a row. Shared by the CLI and the web job.

    The source is marked healthy but *not* successful: authorising proves the credential works,
    it does not mean mail was fetched, and stamping a sync time here would show the user a sync
    that never happened. If the database write fails the freshly stored token is removed again,
    so a half-registered account cannot linger.
    """
    address = email.casefold()
    token_ref = gmail_auth.get_token_ref(address)
    info = json.loads(credentials.to_json())
    info["account"] = address
    store.set(gmail_auth.TOKEN_SLOT, json.dumps(info), qualifier=token_ref)
    try:
        with transaction(conn):
            accounts = EmailAccountRepo(conn)
            existing = accounts.get_by_email(address)
            if existing is None:
                account = accounts.add(address, token_ref=token_ref, label=label)
            elif not existing.enabled:
                account = accounts.set_enabled(existing.account_id, True)
            else:
                account = existing
            SourceStateRepo(conn).mark_enabled(
                source_key(account.account_id), transport=TRANSPORT_NAME
            )
    except Exception:
        store.delete(gmail_auth.TOKEN_SLOT, qualifier=token_ref)
        raise
    return account


def load_rule_set(conn: sqlite3.Connection, settings: Settings) -> tuple[RuleSet, Campaign | None]:
    """Compile the active campaign's rules and mirror them into classification_rule."""
    campaign = CampaignRepo(conn).get_active()
    rs = load_rules(campaign.region_pack if campaign else None, settings.rules_dir)
    RuleRepo(conn).sync(rule_rows(rs))
    return rs, campaign


def own_addresses(conn: sqlite3.Connection) -> frozenset[str]:
    """Every mailbox this install reads, so mail the user sent is never treated as incoming."""
    return frozenset(a.email.casefold() for a in EmailAccountRepo(conn).list())


def sync_account(
    conn: sqlite3.Connection,
    *,
    settings: Settings,
    account: EmailAccount,
    service: Any,
    rs: RuleSet,
    campaign: Campaign | None,
    backfill_days: int | None = None,
    full: bool = False,
    triage: Triager | None = None,
    progress: ProgressHook | None = None,
) -> SyncOutcome:
    """Bring one mailbox up to date and classify whatever landed.

    ``full`` re-lists the whole cycle instead of walking on from the cursor, and re-reads every
    message in that window rather than only the ones no classification has seen.
    """
    state = SyncProgress()
    outcome = SyncOutcome(
        account_id=account.account_id, email=account.email, mode="", progress=state
    )
    budget = gmail_api.Budget(settings.gmail_units_per_minute)
    sources = SourceStateRepo(conn)
    key = source_key(account.account_id)

    def report() -> None:
        if progress is not None:
            progress(state)

    reread: list[EmailMessage] | None = None
    try:
        mode = MODE_BACKFILL if not account.backfill_done else MODE_INCREMENTAL
        if full:
            mode = MODE_FULL
        outcome.mode = mode
        if mode == MODE_FULL:
            cursor = _full(
                conn,
                settings=settings,
                account=account,
                service=service,
                budget=budget,
                rs=rs,
                campaign=campaign,
                state=state,
                report=report,
            )
            # Everything stored, not just what has no classification: a message whose
            # application the user deleted keeps its classification row, so "unclassified"
            # would skip exactly the ones this button exists to bring back.
            #
            # And everything *stored*, not everything in the window: the window is about how
            # far back to ask Gmail, which is a quota question. Re-reading mail that is already
            # on disk costs nothing, and bounding it by the cycle's start date meant that
            # moving that date forward quietly froze every older message on whatever the rules
            # thought of it last time, with no way to reach it again.
            reread = EmailRepo(conn).list_since(account.account_id, since_ms=0)
        elif mode == MODE_BACKFILL:
            cursor = _backfill(
                conn,
                settings=settings,
                account=account,
                service=service,
                budget=budget,
                rs=rs,
                state=state,
                report=report,
                days=backfill_days or settings.backfill_days,
            )
        else:
            try:
                cursor = _incremental(
                    conn,
                    account=account,
                    service=service,
                    budget=budget,
                    rs=rs,
                    settings=settings,
                    state=state,
                    report=report,
                )
            except gmail_api.HistoryExpired:
                outcome.mode = MODE_RESYNC
                cursor = _resync(
                    conn,
                    settings=settings,
                    account=account,
                    service=service,
                    budget=budget,
                    rs=rs,
                    state=state,
                    report=report,
                )
        _classify_pending(
            conn,
            settings=settings,
            rs=rs,
            campaign=campaign,
            state=state,
            report=report,
            account_id=account.account_id,
            messages=reread,
            triage=triage,
            # "Re-sync" means look at all of it again. A verdict is an answer to a question
            # the rules asked, and this button is the user asking the question afresh -- which
            # is the only way back for mail that was waved away in a bulk sweep.
            honour_verdicts=mode != MODE_FULL,
        )
        state.phase = "done"
        report()
        newest = EmailRepo(conn).newest_internal_date_ms(account.account_id)
        sources.mark_success(
            key,
            transport=TRANSPORT_NAME,
            cursor=cursor,
            data_as_of=datetime.fromtimestamp(newest / 1000, tz=UTC) if newest else None,
        )
    except gmail_auth.AuthRequired as e:
        outcome.error = e.__class__.__name__
        outcome.error_detail = str(e)[:200]
        sources.mark_failure(
            key, transport=TRANSPORT_NAME, error_label=outcome.error_detail, auth_required=True
        )
    except Exception as e:
        outcome.error = e.__class__.__name__
        outcome.error_detail = f"{e.__class__.__name__}: {e}"[:200]
        sources.mark_failure(key, transport=TRANSPORT_NAME, error_label=outcome.error_detail)
    return outcome


def _backfill(
    conn: sqlite3.Connection,
    *,
    settings: Settings,
    account: EmailAccount,
    service: Any,
    budget: gmail_api.Budget,
    rs: RuleSet,
    state: SyncProgress,
    report: Callable[[], None],
    days: int,
) -> str:
    """First pass over a mailbox: one wide query, headers for all, bodies for the gated ones.

    The mailbox's historyId is captured *before* listing. Mail that arrives while the backfill
    runs therefore falls after the stored cursor and is picked up by the next incremental run,
    instead of dropping into the gap between "listed" and "finished".
    """
    accounts = EmailAccountRepo(conn)
    profile = gmail_api.fetch_profile(service, budget)
    start_cursor = str(profile.get("historyId") or "")
    accounts.set_backfill_state(account.account_id, from_history_id=start_cursor, done=False)

    _list_and_land(
        conn,
        service=service,
        budget=budget,
        account=account,
        rs=rs,
        query=f"newer_than:{days}d {settings.skip_category_query} -in:spam -in:trash".strip(),
        state=state,
        report=report,
    )
    accounts.set_backfill_state(
        account.account_id, from_history_id=start_cursor, done=True, history_id=start_cursor
    )
    return start_cursor


def _incremental(
    conn: sqlite3.Connection,
    *,
    account: EmailAccount,
    service: Any,
    budget: gmail_api.Budget,
    rs: RuleSet,
    settings: Settings,
    state: SyncProgress,
    report: Callable[[], None],
) -> str:
    """Everything added since the stored cursor.

    With no poller running, a week between syncs is ordinary, and Gmail only guarantees a
    historyId stays usable for about that long. An expired cursor is therefore the normal path
    rather than an exception: it raises HistoryExpired and the caller falls back to _resync.
    """
    cursor = account.history_id
    if not cursor:
        raise gmail_api.HistoryExpired("no cursor stored")
    state.phase = "listing"
    report()
    added, latest = gmail_api.list_history(
        service,
        start_history_id=cursor,
        budget=budget,
        skip_labels=settings.skip_category_labels | SKIP_LABELS,
    )
    todo = [str(m["id"]) for m in added]
    known = EmailRepo(conn).known_gmail_ids(account.account_id, todo)
    todo = [gid for gid in todo if gid not in known]
    state.total = len(todo)
    report()
    _land_many(
        conn,
        service=service,
        budget=budget,
        account=account,
        rs=rs,
        gmail_ids=todo,
        state=state,
        report=report,
    )
    # Only now, with every message stored, is it safe to move the cursor: a crash before this
    # point simply replays the same window.
    EmailAccountRepo(conn).set_history_id(
        account.account_id, latest, last_sync_at=datetime.now(UTC)
    )
    return latest


def _resync(
    conn: sqlite3.Connection,
    *,
    settings: Settings,
    account: EmailAccount,
    service: Any,
    budget: gmail_api.Budget,
    rs: RuleSet,
    state: SyncProgress,
    report: Callable[[], None],
) -> str:
    """Cursor too old: re-list by date from just before the newest message already stored."""
    profile = gmail_api.fetch_profile(service, budget)
    fresh_cursor = str(profile.get("historyId") or "")
    newest = EmailRepo(conn).newest_internal_date_ms(account.account_id)
    if newest:
        after = int(newest / 1000) - RESYNC_OVERLAP_SECONDS
        query = f"after:{after} {settings.skip_category_query} -in:spam -in:trash".strip()
    else:
        query = (
            f"newer_than:{settings.backfill_days}d {settings.skip_category_query}"
            " -in:spam -in:trash"
        ).strip()
    _list_and_land(
        conn,
        service=service,
        budget=budget,
        account=account,
        rs=rs,
        query=query,
        state=state,
        report=report,
    )
    EmailAccountRepo(conn).set_history_id(
        account.account_id, fresh_cursor, last_sync_at=datetime.now(UTC)
    )
    return fresh_cursor


def _full(
    conn: sqlite3.Connection,
    *,
    settings: Settings,
    account: EmailAccount,
    service: Any,
    budget: gmail_api.Budget,
    rs: RuleSet,
    campaign: Campaign | None,
    state: SyncProgress,
    report: Callable[[], None],
) -> str:
    """Re-list the whole cycle, fill the gaps, and fetch the bodies the rules now ask for.

    The incremental path only ever looks past the cursor, so three things stay out of reach
    without this: mail older than the first backfill window, messages whose rows the user
    deleted (their classification row survives, so nothing picks them up again), and bodies the
    rules did not want back when the message was first seen.

    Returns the new cursor. Nothing is deleted here -- a re-sync only adds and updates, and a
    message the user has ruled on is skipped by process_message.
    """
    profile = gmail_api.fetch_profile(service, budget)
    fresh_cursor = str(profile.get("historyId") or "")
    since = _cycle_start(settings, campaign)
    _list_and_land(
        conn,
        service=service,
        budget=budget,
        account=account,
        rs=rs,
        query=f"after:{since} {settings.skip_category_query} -in:spam -in:trash".strip(),
        state=state,
        report=report,
    )
    _upgrade_metadata_only(
        conn,
        service=service,
        budget=budget,
        account=account,
        rs=rs,
        since_ms=since * 1000,
        state=state,
        report=report,
    )
    EmailAccountRepo(conn).set_backfill_state(
        account.account_id, from_history_id=fresh_cursor, done=True, history_id=fresh_cursor
    )
    return fresh_cursor


def _cycle_start(settings: Settings, campaign: Campaign | None) -> int:
    """Epoch second the re-sync window opens at: the cycle's own start date when it has one."""
    if campaign is not None and campaign.starts_on is not None:
        return int(datetime.combine(campaign.starts_on, time.min, tzinfo=UTC).timestamp())
    return int((datetime.now(UTC) - timedelta(days=settings.backfill_days)).timestamp())


def _upgrade_metadata_only(
    conn: sqlite3.Connection,
    *,
    service: Any,
    budget: gmail_api.Budget,
    account: EmailAccount,
    rs: RuleSet,
    since_ms: int,
    state: SyncProgress,
    report: Callable[[], None],
) -> None:
    """Fetch bodies for stored messages the rules would gate in today.

    Most messages are only ever stored as headers, and which ones deserve a body is a rules
    decision that changes every time the packs improve. Messages already stored in full are left
    alone: their text cannot have changed, so re-fetching them would only spend quota.
    """
    messages = EmailRepo(conn).list_metadata_only(account.account_id, since_ms=since_ms)
    addresses = own_addresses(conn)
    todo = [m for m in messages if pipeline.needs_full(rs, m, own_addresses=addresses)]
    if not todo:
        return
    state.phase = "upgrading"
    state.total += len(todo)
    report()
    _land_many(
        conn,
        service=service,
        budget=budget,
        account=account,
        rs=rs,
        gmail_ids=[m.gmail_id for m in todo],
        state=state,
        report=report,
        phase="upgrading",
    )


def _list_and_land(
    conn: sqlite3.Connection,
    *,
    service: Any,
    budget: gmail_api.Budget,
    account: EmailAccount,
    rs: RuleSet,
    query: str,
    state: SyncProgress,
    report: Callable[[], None],
) -> None:
    """List one query's message ids, drop the ones already stored, and land the rest."""
    state.phase = "listing"
    report()
    pairs = list(gmail_api.list_message_ids(service, q=query, budget=budget))
    known = EmailRepo(conn).known_gmail_ids(account.account_id, [gid for gid, _ in pairs])
    todo = [gid for gid, _ in pairs if gid not in known]
    state.total += len(todo)
    report()
    _land_many(
        conn,
        service=service,
        budget=budget,
        account=account,
        rs=rs,
        gmail_ids=todo,
        state=state,
        report=report,
    )


def _land_many(
    conn: sqlite3.Connection,
    *,
    service: Any,
    budget: gmail_api.Budget,
    account: EmailAccount,
    rs: RuleSet,
    gmail_ids: list[str],
    state: SyncProgress,
    report: Callable[[], None],
    phase: str = "fetching",
) -> None:
    """Store headers for each message, and the body for those the rules gate in.

    Oldest first: thread stickiness reads the first mail of a thread to decide which application
    the rest belong to, so processing replies before their opener would defeat it.
    """
    state.phase = phase
    report()
    addresses = own_addresses(conn)
    anchors = rs.phrase_texts("generic_anchor")
    for gmail_id in gmail_ids:
        for attempt in range(RATE_LIMIT_RETRIES + 1):
            try:
                if _land_one(
                    conn,
                    service=service,
                    budget=budget,
                    account=account,
                    rs=rs,
                    gmail_id=gmail_id,
                    anchors=anchors,
                    addresses=addresses,
                ):
                    state.landed += 1
                break
            except gmail_api.RateLimited:
                # Slow down and try the same message again. Dropping mail because Gmail asked
                # us to wait would leave a silent hole in the board.
                if attempt == RATE_LIMIT_RETRIES:
                    raise
                budget.halve()
                budget.sleep(RATE_LIMIT_BACKOFF_SECONDS * attempt)
            except Exception:
                state.errors += 1
                break
        state.done += 1
        if state.done % 25 == 0:
            report()
    report()


def _land_one(
    conn: sqlite3.Connection,
    *,
    service: Any,
    budget: gmail_api.Budget,
    account: EmailAccount,
    rs: RuleSet,
    gmail_id: str,
    anchors: tuple[str, ...],
    addresses: frozenset[str],
) -> bool:
    """Store one message. False when it vanished between listing and fetching."""
    raw = gmail_api.fetch_message(service, gmail_id, fmt="metadata", budget=budget)
    if raw is None:
        return False
    record = gmail_parse.get_message_record(
        account.account_id, raw, "metadata", generic_anchors=anchors
    )
    if pipeline.needs_full(rs, record, own_addresses=addresses):
        full = gmail_api.fetch_message(service, gmail_id, fmt="full", budget=budget)
        if full is not None:
            record = gmail_parse.get_message_record(
                account.account_id, full, "full", generic_anchors=anchors
            )
    _scrub(conn, rs, record)
    EmailRepo(conn).upsert(record)
    return True


def _scrub(conn: sqlite3.Connection, rs: RuleSet, record: EmailMessageCreate) -> None:
    """Fill the *_public columns, the only text an MCP tool or the search may read."""
    record.subject_public = pii.scrub_text(conn, record.subject)
    record.snippet_public = pii.scrub_text(conn, record.snippet)
    sender = match_sender(
        rs,
        from_addr=record.from_addr,
        from_name=record.from_name,
        reply_to_addr=record.reply_to_addr,
        sender_addr=record.sender_addr,
        subject=record.subject,
    )
    # Evidence that the display name is an organisation rather than a person: a role word, or a
    # platform whose rule says the company is exactly what sits in the display name.
    is_org = rs.matches_helper(phrases.DISPLAY_NAME_NOISE, record.from_name) or (
        sender is not None and sender.rule.company_from == "display_name"
    )
    record.from_name_public = pii.scrub_name(
        conn,
        record.from_name,
        is_org=is_org,
        address=record.from_addr,
        suffix_tokens=rs.suffix_tokens(),
    )


def _classify_pending(
    conn: sqlite3.Connection,
    *,
    settings: Settings,
    rs: RuleSet,
    campaign: Campaign | None,
    state: SyncProgress,
    report: Callable[[], None],
    account_id: int | None = None,
    messages: list[EmailMessage] | None = None,
    triage: Triager | None = None,
    honour_verdicts: bool = True,
) -> None:
    """Run the pipeline over every message that has no classification yet."""
    if campaign is None:
        return
    addresses = own_addresses(conn)
    demoted = pipeline.demoted_rules(conn)
    pending = [
        m
        for m in (messages if messages is not None else EmailRepo(conn).iter_unclassified())
        if account_id is None or m.account_id == account_id
    ]
    # The counter changes what it counts here, because so does the work: fetching was about
    # the few messages Gmail still had to hand over, and reading is about every message in the
    # window. Leaving it on the fetch total showed "7 / 7" for the whole of a thousand-message
    # re-read.
    state.phase = "classifying"
    state.total = len(pending)
    state.done = 0
    report()
    for message in pending:
        state.done += 1  # counted on entry: a message that fails still took its turn
        try:
            result = pipeline.process_message(
                conn,
                rs=rs,
                message=message,
                campaign=campaign,
                review_threshold=settings.review_threshold,
                own_addresses=addresses,
                demoted=demoted,
                triage=triage,
                honour_verdicts=honour_verdicts,
                tz=settings.tz,
            )
        except Exception:
            state.errors += 1
            continue
        state.classified += 1
        state.created_events += int(result.created_event)
        state.needs_review += int(result.needs_review)
        if state.classified % 25 == 0:
            report()
    report()


# The classification rows a reset touches. Two kinds, and the second one is the trap: an
# accepted message whose application the user later deleted keeps its verdict and loses its
# link, and a verdict is what makes the pipeline skip a message for good -- so without this it
# would never be read again by anything. A verdict on a hand-entered application still stands,
# and so does an "ignore" on a message that was never attached to anything.
_RESET_SCOPE = (
    "application_id IN (SELECT application_id FROM application WHERE origin = 'auto')"
    " OR (application_id IS NULL AND user_verdict IN ('accepted', 'corrected'))"
)
# A company nobody applied to and that is not the user's employer is one this pass invented.
_ORPHAN_COMPANY = (
    "c.is_current_employer = 0 AND NOT EXISTS"
    " (SELECT 1 FROM application a WHERE a.company_id = c.company_id AND a.origin != 'auto')"
)


@dataclass
class ResetCounts:
    """What ``reset_auto`` is about to remove, or has removed."""

    applications: int = 0
    events: int = 0
    companies: int = 0
    classifications: int = 0


def count_auto(conn: sqlite3.Connection) -> ResetCounts:
    """Dry run of reset_auto, for the confirmation prompt."""
    one = conn.execute(
        "SELECT (SELECT COUNT(*) FROM application WHERE origin = 'auto') AS applications,"
        " (SELECT COUNT(*) FROM application_event e JOIN application a USING (application_id)"
        "  WHERE a.origin = 'auto') AS events,"
        f" (SELECT COUNT(*) FROM email_classification WHERE {_RESET_SCOPE}) AS classifications,"
        f" (SELECT COUNT(*) FROM company c WHERE {_ORPHAN_COMPANY}) AS companies"
    ).fetchone()
    return ResetCounts(
        applications=int(one["applications"]),
        events=int(one["events"]),
        companies=int(one["companies"]),
        classifications=int(one["classifications"]),
    )


def reset_auto(conn: sqlite3.Connection) -> ResetCounts:
    """Delete everything the rules created, so the next pass can build it again.

    Tuning the region packs changes how a message is read, but not the rows an earlier reading
    already wrote: a company named after a recruiter stays named after them for good. This is
    the undo for that, and it is deliberately blunt -- what it removes is exactly what a re-run
    reproduces.

    Hand-entered applications, their events and every message body are left alone. Human
    verdicts are cleared along with the rows they were about, because a verdict that points at a
    deleted application would otherwise make the pipeline skip that message forever.
    """
    counts = count_auto(conn)
    with transaction(conn):
        conn.execute(
            "UPDATE email_classification SET application_id = NULL, event_id = NULL,"
            f" user_verdict = NULL, needs_review = 0, review_reason = NULL WHERE {_RESET_SCOPE}"
        )
        conn.execute("DELETE FROM application WHERE origin = 'auto'")
        conn.execute(f"DELETE FROM company AS c WHERE {_ORPHAN_COMPANY}")
        # One audit row for the whole sweep: the per-row deletes are a bulk statement, and what
        # is worth keeping is that a reset happened and how much it took with it.
        conn.execute(
            "INSERT INTO audit_log(actor, action, table_name, row_id, before_json, source)"
            " VALUES ('user', 'application.reset_auto', 'application', NULL, ?, 'cli')",
            (json.dumps(counts.__dict__, sort_keys=True),),
        )
    return counts


def reclassify_account(
    conn: sqlite3.Connection,
    *,
    settings: Settings,
    rs: RuleSet,
    campaign: Campaign | None,
    account: EmailAccount | None = None,
    triage: Triager | None = None,
    progress: ProgressHook | None = None,
) -> SyncOutcome:
    """Re-run the rules over mail already stored locally. No Gmail request is made.

    This is the loop for tuning the region packs: edit a YAML phrase, re-run, see the numbers
    move. Messages a human has already ruled on are left exactly as they are.
    """
    state = SyncProgress()
    outcome = SyncOutcome(
        account_id=account.account_id if account else 0,
        email=account.email if account else "",
        mode=MODE_RECLASSIFY,
        progress=state,
    )

    def report() -> None:
        if progress is not None:
            progress(state)

    emails = EmailRepo(conn)
    rows = conn.execute(
        "SELECT msg_id FROM email_message"
        + (" WHERE account_id = ?" if account else "")
        + " ORDER BY internal_date_ms",
        (account.account_id,) if account else (),
    ).fetchall()
    messages = [m for m in (emails.get(int(r["msg_id"])) for r in rows) if m is not None]
    state.total = len(messages)
    _classify_pending(
        conn,
        settings=settings,
        rs=rs,
        campaign=campaign,
        state=state,
        report=report,
        messages=messages,
        triage=triage,
    )
    state.phase = "done"
    report()
    return outcome


__all__ = [
    "MODE_BACKFILL",
    "MODE_FULL",
    "MODE_INCREMENTAL",
    "MODE_RECLASSIFY",
    "MODE_RESYNC",
    "ResetCounts",
    "SyncOutcome",
    "SyncProgress",
    "count_auto",
    "get_service",
    "load_rule_set",
    "own_addresses",
    "reclassify_account",
    "register_account",
    "reset_auto",
    "source_key",
    "sync_account",
]
