// The Sources tab: one row per mailbox, plus the in-app Google authorisation flow.
// Nothing here polls Gmail on its own; a mailbox only moves when the user presses a button.
import { CalendarDays, Mail, Plus, RefreshCw, RotateCcw, Unplug } from 'lucide-react';
import { useState } from 'react';
import { Alert } from '@/components/ui/Alert';
import { Button } from '@/components/ui/Button';
import { HealthPill } from '@/components/ui/Chips';
import { EmptyState } from '@/components/ui/EmptyState';
import { PaperCard } from '@/components/ui/PaperCard';
import { ProgressBar } from '@/components/ui/ProgressBar';
import { useApplications } from '@/hooks/useBoard';
import {
  useAssignEvent,
  useDisconnectCalendar,
  useJob,
  useSetSourceEnabled,
  useSources,
  useStartAuth,
  useStartCalendarAuth,
  useStartSync,
  useUnmatchedEvents,
} from '@/hooks/useSources';
import { useCampaign } from '@/lib/campaign';
import { apiMessage } from '@/lib/api';
import { fmtDate } from '@/lib/format';
import { useT } from '@/lib/i18n';
import { useToast } from '@/lib/toast';
import type { JobOut, SourceKind, SourceOut } from '@/lib/types';

/** Which job is being watched: the one the server reports, or one this tab just started. */
function useWatchedJob(started: string | null, reported: JobOut | null) {
  const jobId = started ?? reported?.job_id ?? null;
  const { data } = useJob(jobId);
  return data ?? reported ?? null;
}

/** What this source is. One chip, not two: a mailbox and a calendar are separate sources now,
 *  authorised and synced on their own. lucide has no brand marks, and inventing a Google logo
 *  is worse than an envelope plus the word. */
function KindChip({ kind }: { kind: SourceKind }) {
  const { t } = useT();
  const base =
    'inline-flex items-center gap-1 rounded-full bg-cream-200 px-2 py-0.5 text-[10px] font-semibold text-ink-700';
  return (
    <span className={base}>
      {kind === 'gcal' ? <CalendarDays size={11} /> : <Mail size={11} />}
      {t(kind === 'gcal' ? 'source.kind.calendar' : 'source.kind.gmail')}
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
  const calendarAuth = useStartCalendarAuth();
  const disconnect = useDisconnectCalendar();
  const setEnabled = useSetSourceEnabled();
  const job = useWatchedJob(startedJobId, source.job);
  const busy = job?.status === 'running';
  const isCalendar = source.kind === 'gcal';
  const [showUnmatched, setShowUnmatched] = useState(false);

  return (
    <div className="flex flex-col gap-2 border-t border-cream-300 py-3 first:border-t-0">
      <div className="flex flex-wrap items-center gap-3">
        <KindChip kind={source.kind} />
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
            {t(isCalendar ? 'sources.entries' : 'sources.messages')}:{' '}
            <span className="font-mono">{source.message_count}</span>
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
              { kind: source.kind, accountId: source.account_id },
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
              { kind: source.kind, accountId: source.account_id, full: true },
              { onSuccess: (started) => onStarted(started.job_id) },
            )
          }
        >
          {t('sources.resync')}
        </Button>
        <Button
          size="sm"
          variant="ghost"
          disabled={busy || auth.isPending || calendarAuth.isPending}
          onClick={() =>
            (isCalendar ? calendarAuth : auth).mutate(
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
              { kind: source.kind, accountId: source.account_id, enabled: !source.enabled },
              {
                onSuccess: () =>
                  toast.show(t(source.enabled ? 'sources.disable' : 'sources.enable')),
              },
            )
          }
        >
          {source.enabled ? t('sources.disable') : t('sources.enable')}
        </Button>
        {isCalendar ? (
          <Button
            size="sm"
            variant="ghost"
            leadingIcon={<Unplug size={13} />}
            disabled={busy || disconnect.isPending}
            onClick={() => {
              if (window.confirm(t('sources.disconnect.confirm'))) {
                disconnect.mutate(source.account_id);
              }
            }}
          >
            {t('sources.disconnect')}
          </Button>
        ) : null}
      </div>

      <p className="text-[11px] text-ink-500">
        {t(isCalendar ? 'sources.calendar.hint' : 'sources.resync.hint')}
      </p>

      {isCalendar && source.unmatched_count > 0 ? (
        <button
          type="button"
          className="self-start text-[11px] font-semibold text-ink-700 underline"
          onClick={() => setShowUnmatched((open) => !open)}
        >
          {t('sources.unmatched', { count: source.unmatched_count })}
        </button>
      ) : null}
      {isCalendar && showUnmatched ? <UnmatchedList tz={tz} /> : null}

      {job ? <JobLine job={job} /> : null}
      {sync.isError ? <Alert tone="error">{apiMessage(t, sync.error)}</Alert> : null}
      {auth.isError ? <Alert tone="error">{apiMessage(t, auth.error)}</Alert> : null}
      {calendarAuth.isError ? (
        <Alert tone="error">{apiMessage(t, calendarAuth.error)}</Alert>
      ) : null}
      {disconnect.isError ? <Alert tone="error">{apiMessage(t, disconnect.error)}</Alert> : null}
      {setEnabled.isError ? <Alert tone="error">{apiMessage(t, setEnabled.error)}</Alert> : null}
    </div>
  );
}

/** Calendar entries nothing could be placed automatically. The dropdown is the only way they
 *  ever reach a timeline: the rules may not name a company, so the user does (D39). */
function UnmatchedList({ tz }: { tz: string }) {
  const { t, lang } = useT();
  const { current } = useCampaign();
  const { data: events } = useUnmatchedEvents(true);
  const { data: applications } = useApplications(current?.campaign_id ?? null);
  const assign = useAssignEvent();

  if (!events?.length) return <p className="text-[11px] text-ink-500">{t('sources.none')}</p>;
  return (
    <div className="flex flex-col gap-1 rounded-lg bg-cream-100 p-2">
      {events.map((event) => (
        <div key={event.cal_event_id} className="flex flex-wrap items-center gap-2 text-[11px]">
          <span className="font-mono text-ink-500">{fmtDate(event.starts_at, tz, lang)}</span>
          <span className="text-ink-900 [overflow-wrap:anywhere]">{event.title}</span>
          {event.organizer_domain ? (
            <span className="font-mono text-ink-400">{event.organizer_domain}</span>
          ) : null}
          <select
            className="ml-auto rounded border border-cream-300 bg-white px-1 py-0.5 text-[11px]"
            defaultValue=""
            disabled={assign.isPending}
            onChange={(e) =>
              e.target.value &&
              assign.mutate({
                calEventId: event.cal_event_id,
                applicationId: Number(e.target.value),
              })
            }
          >
            <option value="">{t('sources.assign')}</option>
            {(applications ?? []).map((application) => (
              <option key={application.application_id} value={application.application_id}>
                {application.company}
                {application.role ? ` · ${application.role}` : ''}
              </option>
            ))}
          </select>
        </div>
      ))}
      {assign.isError ? <Alert tone="error">{apiMessage(t, assign.error)}</Alert> : null}
    </div>
  );
}

export function SourcesPanel({ tz }: { tz: string }) {
  const { t } = useT();
  const { data, isLoading, error } = useSources();
  const auth = useStartAuth();
  const calendarAuth = useStartCalendarAuth();
  const mailboxes = (data ?? []).filter((s) => s.kind === 'gmail');
  const [startedByAccount, setStartedByAccount] = useState<Record<string, string>>({});
  const [pendingAuth, setPendingAuth] = useState<string | null>(null);
  const pendingJob = useWatchedJob(pendingAuth, null);

  // A finished authorisation stops being a waiting row: the mailbox itself now carries the
  // state. A failed one stays until the user dismisses it -- clearing it here too was why a
  // rejected consent screen left the page looking as if nothing had happened at all.
  if (pendingAuth && pendingJob && pendingJob.status === 'done') setPendingAuth(null);

  if (error) return <Alert tone="error">{apiMessage(t, error)}</Alert>;

  const sources = data ?? [];
  // Two buttons, because they are two grants (D47): adding a mailbox asks for gmail.readonly,
  // connecting a calendar for calendar.events.readonly, and neither implies the other.
  const addButton = (
    <span className="flex flex-wrap gap-2">
      <Button
        leadingIcon={<Plus size={14} />}
        disabled={auth.isPending || pendingAuth !== null}
        onClick={() => auth.mutate({}, { onSuccess: (started) => setPendingAuth(started.job_id) })}
      >
        {t('sources.add')}
      </Button>
      <Button
        variant="outline"
        leadingIcon={<CalendarDays size={14} />}
        disabled={calendarAuth.isPending || pendingAuth !== null}
        onClick={() =>
          calendarAuth.mutate(
            { login_hint: mailboxes[0]?.email ?? null },
            { onSuccess: (started) => setPendingAuth(started.job_id) },
          )
        }
      >
        {t('sources.add.calendar')}
      </Button>
    </span>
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
            key={source.source}
            source={source}
            tz={tz}
            startedJobId={startedByAccount[source.source] ?? null}
            onStarted={(jobId) =>
              setStartedByAccount((prev) => ({ ...prev, [source.source]: jobId }))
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
        {calendarAuth.isError ? (
          <Alert tone="error">{apiMessage(t, calendarAuth.error)}</Alert>
        ) : null}
      </PaperCard>
      <p className="px-1 font-mono text-[11px] text-ink-500">{t('sources.cli_hint')}</p>
    </div>
  );
}
