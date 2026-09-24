// Mailboxes and the jobs that move them. One hook per endpoint, like useBoard.ts.
// Not built on useApplicationMutation: that helper assumes every mutation returns an
// ApplicationDetail, and none of these do.
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useEffect, useState } from 'react';
import { fetchJson, postJson } from '@/lib/api';
import type { JobOut, SourceOut } from '@/lib/types';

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
      accountId,
      backfillDays,
      full,
    }: {
      accountId: number;
      backfillDays?: number;
      full?: boolean;
    }) =>
      postJson<JobOut>(`/api/sources/${accountId}/sync`, {
        backfill_days: backfillDays ?? null,
        full: full ?? false,
      }),
    onSuccess: refresh,
  });
}

export function useSetSourceEnabled() {
  const refresh = useAfterJob();
  return useMutation({
    mutationFn: ({ accountId, enabled }: { accountId: number; enabled: boolean }) =>
      postJson<SourceOut>(`/api/sources/${accountId}/enabled`, { enabled }),
    onSuccess: refresh,
  });
}
