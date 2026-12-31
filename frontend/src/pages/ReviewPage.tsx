// Needs review: the guesses the rules were not confident enough to act on.
// Accept applies the guess as-is. Correct moves the message somewhere else, and shows a confirm
// card because it deletes the misattributed event. Ignore drops just this one message.
import { useMemo, useState } from "react";
import { Link } from "react-router-dom";
import { Alert } from "@/components/ui/Alert";
import { Button } from "@/components/ui/Button";
import { Pill } from "@/components/ui/Chips";
import { ConfirmCard } from "@/components/ui/ConfirmCard";
import { SourceBadge } from "@/components/ui/Chips";
import { EmptyState } from "@/components/ui/EmptyState";
import { inputClass } from "@/components/ui/Field";
import { PageHeader } from "@/components/ui/PageHeader";
import { PaperCard } from "@/components/ui/PaperCard";
import { useMeta } from "@/hooks/useBoard";
import { useReview, useVerdict } from "@/hooks/useReview";
import { useSources } from "@/hooks/useSources";
import { apiMessage } from "@/lib/api";
import { fmtDate } from "@/lib/format";
import { useT } from "@/lib/i18n";
import { useToast } from "@/lib/toast";
import { NON_PROCESS_CATEGORIES, OUTCOMES } from "@/lib/types";
import type {
  EmailCategory,
  Outcome,
  ReviewItem,
  Track,
  VerdictIn,
} from "@/lib/types";

const NEW_APPLICATION = "new";

/** What the rules concluded, in words rather than codes. */
function Guess({ item }: { item: ReviewItem }) {
  const { t } = useT();
  return (
    <div className="flex flex-wrap items-center gap-2">
      <Pill>
        {item.category === "result" && item.outcome
          ? `${t("category.result")} · ${t(`mail.outcome.${item.outcome}` as never)}`
          : t(`category.${item.category}` as never)}
      </Pill>
      {item.company ? (
        <span className="text-sm text-ink-900 [overflow-wrap:anywhere]">
          {item.company}
        </span>
      ) : null}
      <span className="text-[11px] text-ink-500">
        {t("event.confidence")} {Math.round(item.confidence * 100)}%
      </span>
      {item.review_reason ? (
        <span className="text-[11px] text-ink-500">
          · {t(`review.reason.${item.review_reason}` as never)}
        </span>
      ) : null}
    </div>
  );
}

function Row({
  item,
  tz,
  tracks,
  categories,
  checked,
  onToggle,
}: {
  item: ReviewItem;
  tz: string;
  tracks: Track[];
  categories: EmailCategory[];
  checked: boolean;
  onToggle: (msgId: number, on: boolean) => void;
}) {
  const { t, lang } = useT();
  const toast = useToast();
  const verdict = useVerdict();
  const [correcting, setCorrecting] = useState(false);
  const [target, setTarget] = useState<string>(
    item.candidates[0]
      ? String(item.candidates[0].application_id)
      : NEW_APPLICATION,
  );
  const [companyName, setCompanyName] = useState(item.company ?? "");
  const [track, setTrack] = useState<Track | "">("");
  const [category, setCategory] = useState<EmailCategory>(item.category);
  // A rejection and an offer are both `result`; the correction is not complete without saying
  // which, so the confirm button stays off until it is chosen.
  const [outcome, setOutcome] = useState<Outcome | "">(item.outcome ?? "");

  const creating = target === NEW_APPLICATION;
  const chosen = item.candidates.find(
    (c) => String(c.application_id) === target,
  );
  const targetLabel = creating
    ? companyName.trim() || t("review.new_application")
    : `${chosen?.company ?? ""}${chosen?.role ? ` · ${chosen.role}` : ""}`;
  const currentLabel = item.application_id
    ? (item.candidates.find((c) => c.application_id === item.application_id)
        ?.company ?? String(item.application_id))
    : t("review.confirm.nowhere");
  // A newsletter or a system notice is part of no process, so there is nothing to attach it
  // to. Saying that is a correction in its own right, and a better answer than ignoring it.
  const needsTarget = !NON_PROCESS_CATEGORIES.includes(category);
  const missingTarget = needsTarget && creating && !companyName.trim();
  const missingOutcome = category === "result" && !outcome;
  const categoryLabel = (c: EmailCategory, o: Outcome | "" | null) =>
    c === "result" && o
      ? `${t("category.result")} · ${t(`mail.outcome.${o}` as never)}`
      : t(`category.${c}` as never);

  const targetFields = (
    <>
      <label
        className="text-[11px] text-ink-500"
        htmlFor={`target-${item.msg_id}`}
      >
        {t("review.col.target")}
      </label>
      <select
        id={`target-${item.msg_id}`}
        className={inputClass}
        style={{ width: "auto" }}
        value={target}
        onChange={(e) => setTarget(e.target.value)}
      >
        {item.candidates.map((c) => (
          <option key={c.application_id} value={String(c.application_id)}>
            {c.company}
            {c.role ? ` · ${c.role}` : ""}
          </option>
        ))}
        <option value={NEW_APPLICATION}>{t("review.new_application")}</option>
      </select>
      {creating ? (
        <>
          <input
            className={inputClass}
            style={{ width: "auto" }}
            value={companyName}
            placeholder={t("review.new_application.company")}
            onChange={(e) => setCompanyName(e.target.value)}
            aria-label={t("review.new_application.company")}
          />
          <select
            className={inputClass}
            style={{ width: "auto" }}
            value={track}
            onChange={(e) => setTrack(e.target.value as Track)}
            aria-label={t("pipeline.form.track")}
          >
            <option value="">{t("review.filter.all")}</option>
            {tracks.map((tr) => (
              <option key={tr} value={tr}>
                {t(`track.${tr}`)}
              </option>
            ))}
          </select>
        </>
      ) : null}
    </>
  );

  const send = (body: VerdictIn, done: string) =>
    verdict.mutate(
      { msgId: item.msg_id, body },
      {
        onSuccess: () => {
          setCorrecting(false);
          toast.show(done);
        },
      },
    );

  return (
    <div className="flex flex-col gap-2 border-t border-cream-300 py-3 first:border-t-0">
      <div className="flex items-start gap-3">
        <input
          type="checkbox"
          className="mt-1"
          checked={checked}
          onChange={(e) => onToggle(item.msg_id, e.target.checked)}
          aria-label={item.subject}
        />
        <div className="flex min-w-0 flex-1 flex-col gap-1">
          <div className="flex flex-wrap items-baseline gap-2">
            <span className="text-sm font-semibold text-ink-900 [overflow-wrap:anywhere]">
              {item.subject}
            </span>
            <SourceBadge source="gmail" />
          </div>
          <div className="flex flex-wrap items-center gap-3 text-[11px] text-ink-500">
            <span className="font-mono">{item.from_domain ?? "—"}</span>
            <span className="font-mono">
              {fmtDate(item.received_at, tz, lang)}
            </span>
            <span>{item.account_email}</span>
          </div>
          <Guess item={item} />
        </div>
      </div>

      <div className="flex flex-wrap items-center gap-2 pl-7">
        {/* While correcting, these same controls live inside the confirm card, so the thing
            being edited sits next to the button that applies it. */}
        {correcting ? null : targetFields}

        <span className="ml-auto flex gap-2">
          <Button
            size="sm"
            variant="outline"
            disabled={verdict.isPending}
            onClick={() =>
              send(
                // The name in the box is the user's, so accepting has to carry it: the rules
                // never name a company any more, and for most rows the box is the only name.
                creating
                  ? {
                      verdict: "accept",
                      company_name: companyName.trim() || null,
                      track: track || null,
                    }
                  : { verdict: "accept", application_id: Number(target) },
                t("review.accept"),
              )
            }
          >
            {t("review.accept")}
          </Button>
          <Button
            size="sm"
            variant="ghost"
            disabled={verdict.isPending}
            onClick={() => setCorrecting(true)}
          >
            {t("review.correct")}
          </Button>
          <Button
            size="sm"
            variant="ghost"
            disabled={verdict.isPending}
            onClick={() => send({ verdict: "ignore" }, t("review.ignore"))}
          >
            {t("review.ignore")}
          </Button>
        </span>
      </div>

      {item.application_id ? (
        <Link
          to={`/pipeline/${item.application_id}`}
          className="pl-7 text-[11px] text-ink-500 underline decoration-cream-400"
        >
          {t("review.col.target")}: {currentLabel}
        </Link>
      ) : null}

      {correcting ? (
        <div className="pl-7">
          <ConfirmCard
            eyebrow={t("review.title")}
            badge={<SourceBadge source="gmail" />}
            title={t("review.confirm.correct")}
            before={t("review.confirm.before", {
              from: `${categoryLabel(item.category, item.outcome)} · ${currentLabel}`,
            })}
            after={t("review.confirm.after", {
              to: needsTarget
                ? `${categoryLabel(category, outcome)} · ${targetLabel}`
                : categoryLabel(category, outcome),
            })}
            hint={
              missingOutcome
                ? t("review.correct.need_outcome")
                : missingTarget
                  ? t("review.correct.need_target")
                  : t("review.confirm.hint")
            }
            busy={verdict.isPending}
            confirmDisabled={missingTarget || missingOutcome}
            onCancel={() => setCorrecting(false)}
            onConfirm={() =>
              send(
                {
                  verdict: "correct",
                  category,
                  outcome: category === "result" ? outcome || null : null,
                  ...(needsTarget
                    ? creating
                      ? {
                          company_name: companyName.trim(),
                          track: track || null,
                        }
                      : { application_id: Number(target) }
                    : {}),
                },
                t("review.correct"),
              )
            }
          >
            <div className="flex flex-col gap-2">
              <div className="flex flex-wrap items-center gap-2">
                <label
                  className="text-[11px] text-ink-500"
                  htmlFor={`category-${item.msg_id}`}
                >
                  {t("review.correct.category")}
                </label>
                <select
                  id={`category-${item.msg_id}`}
                  className={inputClass}
                  style={{ width: "auto" }}
                  value={category}
                  onChange={(e) => setCategory(e.target.value as EmailCategory)}
                >
                  {categories.map((c) => (
                    <option key={c} value={c}>
                      {t(`category.${c}` as never)}
                    </option>
                  ))}
                </select>
                {category === "result" ? (
                  <select
                    aria-label={t("review.correct.outcome")}
                    className={inputClass}
                    style={{ width: "auto" }}
                    value={outcome}
                    onChange={(e) => setOutcome(e.target.value as Outcome | "")}
                  >
                    <option value="">{t("review.correct.outcome")}</option>
                    {OUTCOMES.map((o) => (
                      <option key={o} value={o}>
                        {t(`mail.outcome.${o}` as never)}
                      </option>
                    ))}
                  </select>
                ) : null}
              </div>
              {needsTarget ? (
                <div className="flex flex-wrap items-center gap-2">
                  {targetFields}
                </div>
              ) : (
                <p className="text-[11px] text-ink-500">
                  {t("review.correct.no_target")}
                </p>
              )}
            </div>
          </ConfirmCard>
        </div>
      ) : null}

      {verdict.isError ? (
        <div className="pl-7">
          <Alert tone="error">{apiMessage(t, verdict.error)}</Alert>
        </div>
      ) : null}
    </div>
  );
}

export function ReviewPage() {
  const { t } = useT();
  const meta = useMeta();
  const sources = useSources();
  const toast = useToast();
  const [accountId, setAccountId] = useState<number | null>(null);
  const [category, setCategory] = useState<string | null>(null);
  const [selected, setSelected] = useState<Set<number>>(new Set());
  const [progress, setProgress] = useState<{
    done: number;
    total: number;
  } | null>(null);
  const { data, isLoading, error } = useReview({ accountId, category });
  const bulk = useVerdict();

  const items = useMemo(() => data ?? [], [data]);
  const categories = useMemo(
    () => [...new Set(items.map((i) => i.category))].sort(),
    [items],
  );
  // Only what the filters currently show can be acted on: a message selected under one filter
  // and then hidden by another must not be settled by a button the user cannot see.
  const chosen = items.filter((i) => selected.has(i.msg_id));
  const allChosen = items.length > 0 && chosen.length === items.length;

  const toggle = (msgId: number, on: boolean) =>
    setSelected((prev) => {
      const next = new Set(prev);
      if (on) next.add(msgId);
      else next.delete(msgId);
      return next;
    });

  /** Bulk is a loop over the single-item endpoint: one verdict is five tables in one
   *  transaction, and a batch endpoint would need its own partial-failure semantics. Selecting
   *  the whole queue makes the loop long enough to need a counter. */
  const runBulk = async (verdict: "accept" | "ignore") => {
    const batch = chosen;
    setProgress({ done: 0, total: batch.length });
    for (const [i, item] of batch.entries()) {
      await bulk
        .mutateAsync({ msgId: item.msg_id, body: { verdict } })
        .catch(() => undefined);
      setProgress({ done: i + 1, total: batch.length });
    }
    setProgress(null);
    setSelected(new Set());
    toast.show(verdict === "accept" ? t("review.accept") : t("review.ignore"));
  };

  if (error) return <Alert tone="error">{apiMessage(t, error)}</Alert>;

  return (
    <div className="space-y-5 pb-20">
      <PageHeader
        eyebrow={t("review.eyebrow")}
        title={t("review.title")}
        hint={t("review.subtitle")}
        actions={
          <div className="flex flex-wrap gap-2">
            <select
              className={inputClass}
              style={{ width: "auto" }}
              value={accountId ?? ""}
              onChange={(e) =>
                setAccountId(e.target.value ? Number(e.target.value) : null)
              }
              aria-label={t("review.filter.account")}
            >
              <option value="">
                {t("review.filter.account")}: {t("review.filter.all")}
              </option>
              {(sources.data ?? []).map((s) => (
                <option key={s.account_id} value={String(s.account_id)}>
                  {s.email}
                </option>
              ))}
            </select>
            <select
              className={inputClass}
              style={{ width: "auto" }}
              value={category ?? ""}
              onChange={(e) => setCategory(e.target.value || null)}
              aria-label={t("review.filter.category")}
            >
              <option value="">
                {t("review.filter.category")}: {t("review.filter.all")}
              </option>
              {categories.map((c) => (
                <option key={c} value={c}>
                  {t(`category.${c}` as never)}
                </option>
              ))}
            </select>
          </div>
        }
      />

      {!isLoading && items.length === 0 ? (
        <EmptyState
          title={t("review.empty.title")}
          hint={t("review.empty.body")}
        />
      ) : (
        <PaperCard>
          <label className="flex items-center gap-3 border-b border-cream-300 pb-2 text-sm text-ink-700">
            <input
              type="checkbox"
              checked={allChosen}
              ref={(el) => {
                if (el) el.indeterminate = chosen.length > 0 && !allChosen;
              }}
              onChange={(e) =>
                setSelected(
                  e.target.checked
                    ? new Set(items.map((i) => i.msg_id))
                    : new Set(),
                )
              }
            />
            <span>{t("review.select_all")}</span>
            <span className="font-mono text-[11px] text-ink-500">
              {items.length}
            </span>
          </label>
          {items.map((item) => (
            <Row
              key={item.msg_id}
              item={item}
              tz={meta.data?.tz ?? "UTC"}
              tracks={meta.data?.tracks ?? []}
              categories={meta.data?.categories ?? []}
              checked={selected.has(item.msg_id)}
              onToggle={toggle}
            />
          ))}
        </PaperCard>
      )}

      {chosen.length ? (
        <div className="fixed inset-x-0 bottom-0 z-20 border-t border-cream-300 bg-cream-100/95 px-6 py-3 backdrop-blur">
          <div className="mx-auto flex max-w-5xl flex-wrap items-center gap-3">
            <span className="text-sm text-ink-700">
              {progress
                ? t("review.bulk.progress", {
                    done: progress.done,
                    total: progress.total,
                  })
                : t("review.selected", { n: chosen.length })}
            </span>
            <span className="ml-auto flex gap-2">
              <Button
                size="sm"
                variant="outline"
                disabled={bulk.isPending}
                onClick={() => void runBulk("accept")}
              >
                {t("review.bulk.accept", { n: chosen.length })}
              </Button>
              <Button
                size="sm"
                variant="ghost"
                disabled={bulk.isPending}
                onClick={() => void runBulk("ignore")}
              >
                {t("review.bulk.ignore", { n: chosen.length })}
              </Button>
            </span>
          </div>
        </div>
      ) : null}
    </div>
  );
}
