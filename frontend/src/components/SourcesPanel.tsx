// The Sources tab: one row per mailbox, plus the in-app Google authorisation flow.
// Nothing here polls Gmail on its own; a mailbox only moves when the user presses a button.
import { CalendarDays, Mail, Plus, RefreshCw, RotateCcw } from 'lucide-react';
import { useState } from 'react';
import { Alert } from '@/components/ui/Alert';
import { Button } from '@/components/ui/Button';
import { HealthPill } from '@/components/ui/Chips';
import { EmptyState } from '@/components/ui/EmptyState';
import { PaperCard } from '@/components/ui/PaperCard';
import { ProgressBar } from '@/components/ui/ProgressBar';
import {
  useJob,
  useSetSourceEnabled,
  useSources,
  useStartAuth,
  useStartSync,
} from '@/hooks/useSources';
import { apiMessage } from '@/lib/api';
import { fmtDate } from '@/lib/format';
import { useT } from '@/lib/i18n';
import { useToast } from '@/lib/toast';
import type { JobOut, SourceOut } from '@/lib/types';

/** Which job is being watched: the one the server reports, or one this tab just started. */
function useWatchedJob(started: string | null, reported: JobOut | null) {
  const jobId = started ?? reported?.job_id ?? null;
  const { data } = useJob(jobId);
  return data ?? reported ?? null;
}

/** What this mailbox feeds, as a chip each. One consent grants both read-only scopes, so the
 *  calendar chip is shown greyed out rather than hidden: it says what was authorised and what
 *  is not wired up yet. lucide has no brand marks, and inventing a Google logo is worse than
 *  an envelope plus the word. */
function KindChips() {
  const { t } = useT();
  const base = 'inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[10px] font-semibold';
  return (
    <span className="flex items-center gap-1">
      <span className={`${base} bg-cream-200 text-ink-700`}>
        <Mail size={11} />
        {t('source.kind.gmail')}
      </span>
      <span className={`${base} text-ink-400`} title={t('source.kind.calendar.soon')}>
        <CalendarDays size={11} />
        {t('source.kind.calendar')}
      </span>
    </span>
  );
}

function JobLine({ job }: { job: JobOut }) {
  const { t } = useT();
  const p = job.progress;
  if (job.status === 'error') {
    // The code says what kind of failure it was, in the user's language; the detail is the one
    // thing only this failure knows -- which setting, which file -- and is left in English
    // because it comes from the server verbatim.
    return (
      <Alert tone="error">
        <span>{t(`jobs.error.${job.error_code ?? 'job_failed'}` as never)}</span>
        {job.detail && (
          <span className="mt-1 block break-words font-mono text-[11px] opacity-80">
            {job.detail}
          </span>
        )}
      </Alert>
    );
  }
  if (job.status !== 'running') return null;
  if (job.kind === 'auth') {
    return (
      <div className="flex flex-col gap-1">
        <span className="text-xs text-ink-700">
          {t('sources.waiting')}
          <span className="ml-1 animate-pulse">···</span>
        </span>
        <span className="text-[11px] text-ink-500">{t('sources.add.hint')}</span>
      </div>
    );
  }
  const total = p.total ?? 0;
  const done = p.done ?? 0;
  const phase =
    p.phase === 'classifying'
      ? t('sources.classifying')
      : p.phase === 'upgrading'
        ? t('sources.upgrading')
        : t('sources.backfilling');
  return (
    <ProgressBar
      done={done}
      total={total}
      label={total ? `${phase} · ${t('sources.progress', { done, total })}` : t('jobs.running')}
    />
  );
}

function SourceRow({
  source,
  tz,
  startedJobId,
  onStarted,
}: {
  source: SourceOut;
  tz: string;
  startedJobId: string | null;
  onStarted: (jobId: string) => void;
}) {
  const { t, lang } = useT();
  const toast = useToast();
  const sync = useStartSync();
  const auth = useStartAuth();
  const setEnabled = useSetSourceEnabled();
  const job = useWatchedJob(startedJobId, source.job);
  const busy = job?.status === 'running';

  return (
    <div className="flex flex-col gap-2 border-t border-cream-300 py-3 first:border-t-0">
      <div className="flex flex-wrap items-center gap-3">
        <KindChips />
        <span className="text-sm font-semibold text-ink-900 [overflow-wrap:anywhere]">
          {source.email}
        </span>
        <HealthPill
          health={source.enabled ? source.health : 'disabled'}
          hint={source.last_error ?? undefined}
        />
        <span className="ml-auto flex items-center gap-4 text-[11px] text-ink-500">
          <span>
            {t('sources.last_sync')}:{' '}
            <span className="font-mono">
              {source.last_sync_at ? fmtDate(source.last_sync_at, tz, lang) : t('sources.never')}
            </span>
          </span>
          <span>
            {t('sources.messages')}: <span className="font-mono">{source.message_count}</span>
          </span>
        </span>
      </div>

      <div className="flex flex-wrap gap-2">
        <Button
          size="sm"
          variant="outline"
          leadingIcon={<RefreshCw size={13} />}
          disabled={busy || !source.enabled || sync.isPending}
          onClick={() =>
            sync.mutate(
              { accountId: source.account_id },
              { onSuccess: (started) => onStarted(started.job_id) },
            )
          }
        >
          {t('sources.sync_now')}
        </Button>
        <Button
          size="sm"
          variant="outline"
          leadingIcon={<RotateCcw size={13} />}
          disabled={busy || !source.enabled || sync.isPending}
          onClick={() =>
            sync.mutate(
              { accountId: source.account_id, full: true },
              { onSuccess: (started) => onStarted(started.job_id) },
            )
          }
        >
          {t('sources.resync')}
        </Button>
        <Button
          size="sm"
          variant="ghost"
          disabled={busy || auth.isPending}
          onClick={() =>
            auth.mutate(
              { login_hint: source.email },
              { onSuccess: (started) => onStarted(started.job_id) },
            )
          }
        >
          {t('sources.reauthorise')}
        </Button>
        <Button
          size="sm"
          variant="ghost"
          disabled={busy || setEnabled.isPending}
          onClick={() =>
            setEnabled.mutate(
              { accountId: source.account_id, enabled: !source.enabled },
              {
                onSuccess: () =>
                  toast.show(t(source.enabled ? 'sources.disable' : 'sources.enable')),
              },
            )
          }
        >
          {source.enabled ? t('sources.disable') : t('sources.enable')}
        </Button>
      </div>

      <p className="text-[11px] text-ink-500">{t('sources.resync.hint')}</p>

      {job ? <JobLine job={job} /> : null}
      {sync.isError ? <Alert tone="error">{apiMessage(t, sync.error)}</Alert> : null}
      {auth.isError ? <Alert tone="error">{apiMessage(t, auth.error)}</Alert> : null}
      {setEnabled.isError ? <Alert tone="error">{apiMessage(t, setEnabled.error)}</Alert> : null}
    </div>
  );
}

export function SourcesPanel({ tz }: { tz: string }) {
  const { t } = useT();
  const { data, isLoading, error } = useSources();
  const auth = useStartAuth();
  const [startedByAccount, setStartedByAccount] = useState<Record<number, string>>({});
  const [pendingAuth, setPendingAuth] = useState<string | null>(null);
  const pendingJob = useWatchedJob(pendingAuth, null);

  // A finished authorisation stops being a waiting row: the mailbox itself now carries the
  // state. A failed one stays until the user dismisses it -- clearing it here too was why a
  // rejected consent screen left the page looking as if nothing had happened at all.
  if (pendingAuth && pendingJob && pendingJob.status === 'done') setPendingAuth(null);

  if (error) return <Alert tone="error">{apiMessage(t, error)}</Alert>;

  const sources = data ?? [];
  const addButton = (
    <Button
      leadingIcon={<Plus size={14} />}
      disabled={auth.isPending || pendingAuth !== null}
      onClick={() =>
        auth.mutate({}, { onSuccess: (started) => setPendingAuth(started.job_id) })
      }
    >
      {t('sources.add')}
    </Button>
  );

  if (!isLoading && sources.length === 0 && !pendingAuth) {
    return (
      <div className="flex flex-col gap-3">
        <EmptyState
          title={t('sources.empty.title')}
          hint={t('sources.empty.body')}
          action={addButton}
        />
        {auth.isError ? <Alert tone="error">{apiMessage(t, auth.error)}</Alert> : null}
      </div>
    );
  }

  return (
    <div className="flex flex-col gap-3">
      <PaperCard>
        <div className="mb-1 flex items-center justify-between gap-3">
          <h2 className="hand-body text-lg text-ink-900">{t('sources.title')}</h2>
          {addButton}
        </div>
        <p className="mb-2 text-[11px] text-ink-500">{t('sources.no_poller')}</p>
        {sources.map((source) => (
          <SourceRow
            key={source.account_id}
            source={source}
            tz={tz}
            startedJobId={startedByAccount[source.account_id] ?? null}
            onStarted={(jobId) =>
              setStartedByAccount((prev) => ({ ...prev, [source.account_id]: jobId }))
            }
          />
        ))}
        {pendingAuth ? (
          <div className="flex flex-col gap-2 border-t border-cream-300 py-3">
            {pendingJob ? <JobLine job={pendingJob} /> : null}
            <Button size="sm" variant="ghost" onClick={() => setPendingAuth(null)}>
              {t('sources.cancel_waiting')}
            </Button>
          </div>
        ) : null}
        {auth.isError ? <Alert tone="error">{apiMessage(t, auth.error)}</Alert> : null}
      </PaperCard>
      <p className="px-1 font-mono text-[11px] text-ink-500">{t('sources.cli_hint')}</p>
    </div>
  );
}
