// Mailboxes and the jobs that move them. One hook per endpoint, like useBoard.ts.
// Not built on useApplicationMutation: that helper assumes every mutation returns an
// ApplicationDetail, and none of these do.
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { fetchJson, postJson } from '@/lib/api';
import type { JobOut, SourceOut } from '@/lib/types';

/** How often a running job is polled. Consent waits on a human; a backfill takes minutes. */
export const JOB_POLL_MS = 1500;

export function useSources() {
  return useQuery({ queryKey: ['sources'], queryFn: () => fetchJson<SourceOut[]>('/api/sources') });
}

/** Poll one job while it runs. A 404 means the server restarted and forgot it: stop polling. */
export function useJob(jobId: string | null) {
  return useQuery({
    queryKey: ['jobs', jobId],
    queryFn: () => fetchJson<JobOut>(`/api/jobs/${jobId}`),
    enabled: jobId !== null,
    retry: false,
    refetchInterval: (query) =>
      query.state.data?.status === 'running' ? JOB_POLL_MS : false,
  });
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
    mutationFn: ({ accountId, backfillDays }: { accountId: number; backfillDays?: number }) =>
      postJson<JobOut>(`/api/sources/${accountId}/sync`, { backfill_days: backfillDays ?? null }),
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
