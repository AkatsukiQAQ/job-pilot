// The review queue. The count is global, not per campaign: a message whose company could not
// be resolved belongs to no cycle, so filtering by the selected one would hide it everywhere.
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { fetchJson, postJson } from '@/lib/api';
import type { ReviewItem, VerdictIn } from '@/lib/types';

interface CountOut {
  count: number;
}

export function useReview(filters: { accountId?: number | null; category?: string | null } = {}) {
  const params = new URLSearchParams();
  if (filters.accountId != null) params.set('account_id', String(filters.accountId));
  if (filters.category) params.set('category', filters.category);
  const query = params.toString();
  return useQuery({
    queryKey: ['review', 'list', filters.accountId ?? null, filters.category ?? null],
    queryFn: () => fetchJson<ReviewItem[]>(`/api/review${query ? `?${query}` : ''}`),
  });
}

export function useReviewCount() {
  return useQuery({
    queryKey: ['review', 'count'],
    queryFn: () => fetchJson<CountOut>('/api/review/count'),
  });
}

export function useVerdict() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ msgId, body }: { msgId: number; body: VerdictIn }) =>
      postJson<CountOut>(`/api/review/${msgId}`, body),
    onSuccess: () => {
      // A verdict can create an application, move an event and change a status, so the board
      // and every application detail are stale too.
      void qc.invalidateQueries({ queryKey: ['review'] });
      void qc.invalidateQueries({ queryKey: ['campaigns'] });
      void qc.invalidateQueries({ queryKey: ['applications'] });
    },
  });
}
