// Mailboxes and the jobs that move them. One hook per endpoint, like useBoard.ts.
// Not built on useApplicationMutation: that helper assumes every mutation returns an
// ApplicationDetail, and none of these do.
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useEffect, useState } from 'react';
import { fetchJson, postJson } from '@/lib/api';
import type { CalendarEventOut, JobOut, SourceKind, SourceOut } from '@/lib/types';

/** Routes differ per source kind: a mailbox is `/sources/<id>/...`, a calendar is
 *  `/sources/calendar/<id>/...`. One helper so every caller gets the same prefix. */
function sourcePath(kind: SourceKind, accountId: number): string {
  return kind === 'gcal' ? `/api/sources/calendar/${accountId}` : `/api/sources/${accountId}`;
}

/** How often a running job is polled. Consent waits on a human; a backfill takes minutes. */
export const JOB_POLL_MS = 1500;

export function useSources() {
  return useQuery({ queryKey: ['sources'], queryFn: () => fetchJson<SourceOut[]>('/api/sources') });
}

/** Poll one job while it runs. A 404 means the server restarted and forgot it: stop polling.
 *
 *  The refresh belongs to the *end* of the job, not to its start: authorising adds a mailbox
 *  and a backfill fills the board, and neither exists yet when the POST returns. Nothing else
 *  would fetch it either -- the query client does not refetch on window focus, so without this
 *  the user comes back from the Google consent tab to a page that still says "no mailboxes". */
export function useJob(jobId: string | null) {
  const qc = useQueryClient();
  const [settled, setSettled] = useState<string | null>(null);
  const query = useQuery({
    queryKey: ['jobs', jobId],
    queryFn: () => fetchJson<JobOut>(`/api/jobs/${jobId}`),
    enabled: jobId !== null,
    retry: false,
    refetchInterval: (q) => (q.state.data?.status === 'running' ? JOB_POLL_MS : false),
  });

  const status = query.data?.status;
  useEffect(() => {
    if (!jobId || !status || status === 'running' || settled === jobId) return;
    setSettled(jobId);
    void qc.invalidateQueries({ queryKey: ['sources'] });
    void qc.invalidateQueries({ queryKey: ['campaigns'] });
    void qc.invalidateQueries({ queryKey: ['review'] });
  }, [jobId, status, settled, qc]);

  return query;
}

/** Everything a finished job may have changed: mailboxes, the board, the review queue. */
function useAfterJob() {
  const qc = useQueryClient();
  return () => {
    void qc.invalidateQueries({ queryKey: ['sources'] });
    void qc.invalidateQueries({ queryKey: ['campaigns'] });
    void qc.invalidateQueries({ queryKey: ['review'] });
  };
}

export function useStartAuth() {
  const refresh = useAfterJob();
  return useMutation({
    mutationFn: (body: { login_hint?: string | null; label?: string | null }) =>
      postJson<JobOut>('/api/sources/google/auth', body),
    onSuccess: refresh,
  });
}

export function useStartSync() {
  const refresh = useAfterJob();
  return useMutation({
    mutationFn: ({
      kind,
      accountId,
      backfillDays,
      full,
    }: {
      kind: SourceKind;
      accountId: number;
      backfillDays?: number;
      full?: boolean;
    }) =>
      postJson<JobOut>(`${sourcePath(kind, accountId)}/sync`, {
        backfill_days: backfillDays ?? null,
        full: full ?? false,
      }),
    onSuccess: refresh,
  });
}

export function useSetSourceEnabled() {
  const refresh = useAfterJob();
  return useMutation({
    mutationFn: ({
      kind,
      accountId,
      enabled,
    }: {
      kind: SourceKind;
      accountId: number;
      enabled: boolean;
    }) => postJson<SourceOut>(`${sourcePath(kind, accountId)}/enabled`, { enabled }),
    onSuccess: refresh,
  });
}

/** Connect a calendar. The server reuses a mailbox grant that already covers the calendar
 *  scope, so this often finishes without a consent screen at all. */
export function useStartCalendarAuth() {
  const refresh = useAfterJob();
  return useMutation({
    mutationFn: (body: { login_hint?: string | null; label?: string | null }) =>
      postJson<JobOut>('/api/sources/calendar/auth', body),
    onSuccess: refresh,
  });
}

export function useDisconnectCalendar() {
  const refresh = useAfterJob();
  return useMutation({
    mutationFn: (accountId: number) =>
      fetchJson<void>(`/api/sources/calendar/${accountId}`, { method: 'DELETE' }),
    onSuccess: refresh,
  });
}

/** Entries no application could be found for. Nothing is guessed here: the user places them. */
export function useUnmatchedEvents(enabled: boolean) {
  return useQuery({
    queryKey: ['calendar', 'unmatched'],
    queryFn: () => fetchJson<CalendarEventOut[]>('/api/calendar/unmatched'),
    enabled,
  });
}

export function useAssignEvent() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      calEventId,
      applicationId,
    }: {
      calEventId: number;
      applicationId: number | null;
    }) =>
      postJson<CalendarEventOut>(`/api/calendar/${calEventId}/assign`, {
        application_id: applicationId,
      }),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ['calendar'] });
      void qc.invalidateQueries({ queryKey: ['sources'] });
      void qc.invalidateQueries({ queryKey: ['applications'] });
      void qc.invalidateQueries({ queryKey: ['application'] });
    },
  });
}
