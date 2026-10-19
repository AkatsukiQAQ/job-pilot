"""Background jobs for the two things that cannot finish inside one HTTP request.

Google consent waits for the user to click through a browser (up to
``oauth_timeout_seconds``), and a 180-day backfill runs for roughly twenty minutes. Both get a
daemon thread and an in-memory status row the frontend polls.

This is deliberately not a scheduler: nothing here starts on its own (decision D36). The runner
only holds jobs the user asked for, and forgetting them on restart is fine because every
database write the jobs make is idempotent and resumable.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

KIND_AUTH = "auth"
KIND_SYNC = "sync"
STATUS_RUNNING = "running"
STATUS_DONE = "done"
STATUS_ERROR = "error"
# Finished jobs are kept this long so a slow poll still sees the outcome.
KEEP_FINISHED_SECONDS = 3600


class JobBusy(RuntimeError):
    """A job of this kind is already running for this account."""


@dataclass
class Job:
    job_id: str
    kind: str
    account_id: int | None
    # Which source this job belongs to ('gmail:1', 'gcal:1'): two sources may share a numeric
    # account id, and a calendar sync must not look busy because the mailbox is syncing.
    source: str | None = None
    status: str = STATUS_RUNNING
    progress: dict[str, Any] = field(default_factory=dict)
    result: dict[str, Any] | None = None
    error: str | None = None
    # One line of plain text for the user: which setting, which file, which mailbox. The code
    # is a closed set the UI translates; this is the part only the failure itself knows.
    detail: str | None = None
    started_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    finished_at: datetime | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "kind": self.kind,
            "account_id": self.account_id,
            "source": self.source,
            "status": self.status,
            "progress": dict(self.progress),
            "result": self.result,
            "error": self.error,
            "detail": self.detail,
            "started_at": self.started_at.isoformat(),
            "finished_at": self.finished_at.isoformat() if self.finished_at else None,
        }


class JobRunner:
    """One instance per application, created in create_app and kept on app.state.

    Never a module-level singleton: the tests build several apps in one process, and shared
    state would leak a job from one TestClient into the next.
    """

    def __init__(self) -> None:
        self._jobs: dict[str, Job] = {}
        self._lock = threading.Lock()

    def start(
        self,
        kind: str,
        account_id: int | None,
        fn: Callable[[Job], dict[str, Any] | None],
        source: str | None = None,
    ) -> Job:
        """Run ``fn`` on a daemon thread. ``fn`` receives the Job so it can report progress.

        Raises JobBusy when the same account already has work in flight, or when a consent flow
        is running anywhere: consent temporarily mutates a process-wide environment variable, so
        two at once would race.
        """
        with self._lock:
            self._prune()
            for job in self._jobs.values():
                if job.status != STATUS_RUNNING:
                    continue
                same_source = (
                    job.source == source if source is not None else job.account_id == account_id
                )
                if same_source or (kind == KIND_AUTH and job.kind == KIND_AUTH):
                    raise JobBusy(job.job_id)
            job = Job(job_id=uuid4().hex, kind=kind, account_id=account_id, source=source)
            self._jobs[job.job_id] = job

        def run() -> None:
            try:
                job.result = fn(job)
                job.status = STATUS_DONE
            except Exception as e:
                job.status = STATUS_ERROR
                # A worker that already knows the underlying failure attaches a `code`; the
                # sync service, for instance, catches the Gmail exception itself.
                job.error = str(getattr(e, "code", "") or e.__class__.__name__)
                job.detail = str(e).strip()[:200] or e.__class__.__name__
            finally:
                job.finished_at = datetime.now(UTC)

        threading.Thread(target=run, name=f"jobpilot-{kind}", daemon=True).start()
        return job

    def get(self, job_id: str) -> Job | None:
        return self._jobs.get(job_id)

    def for_account(self, account_id: int) -> Job | None:
        """The running job for one account, if any."""
        return next(
            (
                j
                for j in self._jobs.values()
                if j.account_id == account_id and j.status == STATUS_RUNNING
            ),
            None,
        )

    def for_source(self, source: str) -> Job | None:
        """The running job for one source ('gmail:1', 'gcal:1'), if any."""
        return next(
            (j for j in self._jobs.values() if j.source == source and j.status == STATUS_RUNNING),
            None,
        )

    def running(self, kind: str | None = None) -> list[Job]:
        return [
            j
            for j in self._jobs.values()
            if j.status == STATUS_RUNNING and (kind is None or j.kind == kind)
        ]

    def _prune(self) -> None:
        now = datetime.now(UTC)
        stale = [
            job_id
            for job_id, job in self._jobs.items()
            if job.finished_at is not None
            and (now - job.finished_at).total_seconds() > KEEP_FINISHED_SECONDS
        ]
        for job_id in stale:
            del self._jobs[job_id]


__all__ = [
    "KIND_AUTH",
    "KIND_SYNC",
    "STATUS_DONE",
    "STATUS_ERROR",
    "STATUS_RUNNING",
    "Job",
    "JobBusy",
    "JobRunner",
]
