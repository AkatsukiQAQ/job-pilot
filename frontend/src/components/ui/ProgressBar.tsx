// Determinate progress for a backfill. Indeterminate (total unknown yet) shows a quiet pulse.
export function ProgressBar({
  done,
  total,
  label,
}: {
  done: number;
  total: number;
  label?: string;
}) {
  const known = total > 0;
  const pct = known ? Math.min(100, Math.round((done / total) * 100)) : 0;
  return (
    <div className="flex flex-col gap-1">
      <div
        className="h-1.5 w-full overflow-hidden rounded-full bg-cream-200"
        role="progressbar"
        aria-valuenow={known ? done : undefined}
        aria-valuemin={0}
        aria-valuemax={known ? total : undefined}
        aria-label={label}
      >
        <div
          className={[
            'h-full rounded-full bg-ink-900 transition-[width] duration-300',
            known ? '' : 'w-1/4 animate-pulse',
          ].join(' ')}
          style={known ? { width: `${pct}%` } : undefined}
        />
      </div>
      {label ? <span className="font-mono text-[11px] text-ink-500">{label}</span> : null}
    </div>
  );
}
