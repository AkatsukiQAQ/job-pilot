"""How well a run went, in the three readings that mean different things.

1. **Strict** -- the exact category. The number everyone quotes and the least useful alone: it
   scores "a fixed interview time read as a request to pick one" the same as "a rejection read
   as newsletter", and only one of those loses a process.
2. **Grouped** -- what the classification *does*: write a timeline event, attach quietly to an
   existing application, or nothing at all. The groups come from the product's own constants, so
   a change to the behaviour changes the metric with it. A grouped hit with the wrong category
   earns half.
3. **Action recall and false alarms** -- of the mail that really announces a step, how much
   reaches the board; and of the mail that is nothing, how much is dragged in. The false-alarm
   rate is computed on the random slice only: the other two slices were built by searching for
   particular things, so a rate over them describes the search, not the mailbox.

Two more tables answer questions the three readings cannot: whether the review queue catches the
errors (an error that is never queued is one you cannot see), and whether a reported confidence
means anything at all.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from itertools import pairwise

from jobpilot.domain import NON_PROCESS_CATEGORIES, EmailCategory
from jobpilot.evals.dataset import Pool, RunRow

GROUP_PROCESS = "process"
GROUP_ATTACH = "attach"
GROUP_NONE = "none"
BUCKETS = (0.0, 0.5, 0.6, 0.7, 0.8, 0.9, 1.01)

# A portal notice is its own group: it moves no state by itself, but unlike `other` it is a
# step a human must take. Calling it a state change and calling it nothing are different mistakes.
_ATTACH: frozenset[EmailCategory] = frozenset({EmailCategory.PORTAL})


def group_of(category: EmailCategory) -> str:
    if category in NON_PROCESS_CATEGORIES:
        return GROUP_NONE
    if category in _ATTACH:
        return GROUP_ATTACH
    return GROUP_PROCESS


@dataclass
class Bucket:
    low: float
    high: float
    n: int = 0
    mean_confidence: float = 0.0
    accuracy: float = 0.0


@dataclass
class CategoryScore:
    category: str
    n_true: int = 0
    n_predicted: int = 0
    hits: int = 0

    @property
    def recall(self) -> float:
        return self.hits / self.n_true if self.n_true else 0.0

    @property
    def precision(self) -> float:
        return self.hits / self.n_predicted if self.n_predicted else 0.0


@dataclass
class QueueStats:
    flagged: int = 0
    flagged_wrong: int = 0
    errors: int = 0
    silent_errors: int = 0
    silent_process_errors: int = 0

    @property
    def queue_precision(self) -> float:
        """Of the rows sent to review, how many were actually wrong. A queue full of correct
        rows costs attention and teaches nothing."""
        return self.flagged_wrong / self.flagged if self.flagged else 0.0

    @property
    def silent_share(self) -> float:
        return self.silent_errors / self.errors if self.errors else 0.0


@dataclass
class Report:
    n: int = 0
    strict: float = 0.0
    grouped: float = 0.0
    weighted: float = 0.0
    action_recall: float | None = None
    action_recall_strict: float | None = None
    false_alarm: float | None = None
    false_alarm_n: int = 0
    asked: int = 0
    elapsed_ms: int = 0
    backends: tuple[str, ...] = ()
    variants: tuple[str, ...] = ()
    by_pool: dict[str, int] = field(default_factory=dict)
    per_category: list[CategoryScore] = field(default_factory=list)
    confusions: list[tuple[str, str, int]] = field(default_factory=list)
    queue: QueueStats = field(default_factory=QueueStats)
    calibration: list[Bucket] = field(default_factory=list)
    ece: float = 0.0


def _calibration(rows: list[RunRow]) -> tuple[list[Bucket], float]:
    buckets: list[Bucket] = []
    total = len(rows)
    ece = 0.0
    for low, high in pairwise(BUCKETS):
        inside = [r for r in rows if low <= r.confidence < high]
        if not inside:
            continue
        accuracy = sum(r.truth == r.predicted for r in inside) / len(inside)
        mean = sum(r.confidence for r in inside) / len(inside)
        buckets.append(
            Bucket(
                low=low, high=min(high, 1.0), n=len(inside), mean_confidence=mean, accuracy=accuracy
            )
        )
        ece += (len(inside) / total) * abs(accuracy - mean) if total else 0.0
    return buckets, ece


def score(rows: list[RunRow], *, top_confusions: int = 10) -> Report:
    report = Report(n=len(rows))
    if not rows:
        return report

    strict_hits = 0
    grouped_hits = 0
    weighted = 0.0
    per: dict[str, CategoryScore] = {}
    confusions: Counter[tuple[str, str]] = Counter()
    queue = QueueStats()
    for row in rows:
        truth, predicted = row.truth, row.predicted
        hit = truth == predicted
        same_group = group_of(truth) == group_of(predicted)
        strict_hits += int(hit)
        grouped_hits += int(same_group)
        weighted += 1.0 if hit else (0.5 if same_group else 0.0)

        per.setdefault(truth.value, CategoryScore(truth.value)).n_true += 1
        per.setdefault(predicted.value, CategoryScore(predicted.value)).n_predicted += 1
        if hit:
            per[truth.value].hits += 1
        else:
            confusions[(truth.value, predicted.value)] += 1
            queue.errors += 1
            if not row.needs_review:
                queue.silent_errors += 1
                if group_of(truth) == GROUP_PROCESS:
                    queue.silent_process_errors += 1
        if row.needs_review:
            queue.flagged += 1
            queue.flagged_wrong += int(not hit)

    report.strict = strict_hits / len(rows)
    report.grouped = grouped_hits / len(rows)
    report.weighted = weighted / len(rows)
    report.per_category = sorted(per.values(), key=lambda c: (-c.n_true, c.category))
    report.confusions = [(t, p, n) for (t, p), n in confusions.most_common(top_confusions)]
    report.queue = queue
    report.calibration, report.ece = _calibration(rows)
    report.asked = sum(r.asked for r in rows)
    report.elapsed_ms = sum(r.elapsed_ms for r in rows)
    report.backends = tuple(sorted({r.backend for r in rows if r.backend}))
    report.variants = tuple(sorted({r.variant for r in rows}))
    for row in rows:
        report.by_pool[row.pool] = report.by_pool.get(row.pool, 0) + 1

    should_act = [r for r in rows if group_of(r.truth) == GROUP_PROCESS]
    if should_act:
        report.action_recall = sum(
            group_of(r.predicted) == GROUP_PROCESS for r in should_act
        ) / len(should_act)
        report.action_recall_strict = sum(r.truth == r.predicted for r in should_act) / len(
            should_act
        )

    # Only the random slice describes the mailbox; the others were built by looking for things.
    nothing = [r for r in rows if r.pool == "random" and group_of(r.truth) == GROUP_NONE]
    report.false_alarm_n = len(nothing)
    if nothing:
        report.false_alarm = sum(group_of(r.predicted) != GROUP_NONE for r in nothing) / len(
            nothing
        )
    return report


def filtered(
    rows: list[RunRow], *, pool: Pool | None = None, split: str | None = None
) -> list[RunRow]:
    out = rows
    if pool is not None:
        out = [r for r in out if r.pool == pool]
    if split is not None:
        out = [r for r in out if r.split == split]
    return out


def _pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value * 100:5.1f}%"


def render(report: Report, *, title: str = "run", baseline: Report | None = None) -> str:
    """A plain-text report: printed to the terminal and written next to the run file."""

    def delta(now: float | None, before: float | None) -> str:
        if baseline is None or now is None or before is None:
            return ""
        return f"  ({(now - before) * 100:+.1f})"

    lines: list[str] = []
    lines.append(f"# {title}")
    lines.append(
        f"messages {report.n}"
        + (f"  backend {', '.join(report.backends)}" if report.backends else "")
        + (f"  variant {', '.join(report.variants)}" if report.variants else "")
    )
    lines.append(
        "slices  " + "  ".join(f"{name}={count}" for name, count in sorted(report.by_pool.items()))
    )
    lines.append("")
    lines.append("## headline")
    b = baseline
    lines.append(
        f"grouped hit     {_pct(report.grouped)}{delta(report.grouped, b.grouped if b else None)}"
    )
    lines.append(
        f"weighted hit    {_pct(report.weighted)}{delta(report.weighted, b.weighted if b else None)}"
    )
    lines.append(
        f"strict hit      {_pct(report.strict)}{delta(report.strict, b.strict if b else None)}"
    )
    lines.append(
        f"action recall   {_pct(report.action_recall)}"
        f"{delta(report.action_recall, b.action_recall if b else None)}"
        f"   (strict {_pct(report.action_recall_strict)})"
    )
    lines.append(
        f"false alarm     {_pct(report.false_alarm)}"
        f"{delta(report.false_alarm, b.false_alarm if b else None)}"
        f"   (random slice, n={report.false_alarm_n})"
    )
    lines.append("")
    lines.append("## queue")
    q = report.queue
    lines.append(f"errors                {q.errors}")
    lines.append(f"sent to review        {q.flagged}  (of which wrong: {q.flagged_wrong})")
    lines.append(f"queue precision       {_pct(q.queue_precision)}")
    lines.append(
        f"errors never queued   {q.silent_errors}  ({_pct(q.silent_share)} of errors),"
        f" of which should have reached the board: {q.silent_process_errors}"
    )
    lines.append("")
    lines.append("## confidence")
    lines.append(f"ECE {report.ece:.3f}   (0 = the number means what it says)")
    for bucket in report.calibration:
        lines.append(
            f"  {bucket.low:.1f}-{bucket.high:.2f}  n={bucket.n:4d}"
            f"  says {bucket.mean_confidence:.2f}  is {bucket.accuracy:.2f}"
        )
    lines.append("")
    lines.append("## per category (truth)")
    for item in report.per_category:
        if not item.n_true and not item.n_predicted:
            continue
        lines.append(
            f"  {item.category:<20} n={item.n_true:3d}"
            f"  recall {_pct(item.recall)}  precision {_pct(item.precision)}"
            f"  (predicted {item.n_predicted})"
        )
    lines.append("")
    lines.append("## most common confusions")
    for truth, predicted, count in report.confusions:
        lines.append(f"  {count:3d}  {truth} -> {predicted}")
    if report.asked:
        seconds = report.elapsed_ms / 1000
        lines.append("")
        lines.append(f"triager asked {report.asked} times, {seconds:.1f}s in backend calls")
    return "\n".join(lines) + "\n"


def changes(new: list[RunRow], old: list[RunRow], *, limit: int = 20) -> list[str]:
    """Messages whose correctness changed between two runs -- the only rows worth re-reading."""
    before = {r.gmail_id: r for r in old}
    moved: list[str] = []
    for row in new:
        was = before.get(row.gmail_id)
        if was is None or was.predicted == row.predicted:
            continue
        mark = (
            "fixed"
            if row.predicted == row.truth
            else ("broke" if was.predicted == was.truth else "moved")
        )
        moved.append(
            f"  {mark:<5} {row.truth.value}: {was.predicted.value} -> {row.predicted.value}"
            f"  [{row.gmail_id}]"
        )
    return moved[:limit]


__all__ = [
    "GROUP_ATTACH",
    "GROUP_NONE",
    "GROUP_PROCESS",
    "Report",
    "changes",
    "filtered",
    "group_of",
    "render",
    "score",
]
