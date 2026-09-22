// Small labelled marks: status chip (12 states), source badge, generic pill.
import { Calendar, FileArchive, FileInput, Mail, MessageCircle, PencilLine } from 'lucide-react';
import type { ReactNode } from 'react';
import { useT } from '@/lib/i18n';
import { healthIsHollow, healthStyle, sourceIconColor, statusStyle } from '@/lib/status';
import type { Health, Source, Status } from '@/lib/types';

export function Pill({
  children,
  className,
  title,
}: {
  children: ReactNode;
  className?: string;
  title?: string;
}) {
  return (
    <span
      title={title}
      className={[
        'inline-flex items-center gap-1.5 rounded-full bg-cream-200 px-2 py-0.5 text-[11px] font-semibold text-ink-700',
        className ?? '',
      ].join(' ')}
    >
      {children}
    </span>
  );
}

export function StatusChip({
  status,
  autoStatus,
}: {
  status: Status;
  /** When given and different from `status`, shows the "set by you" pencil with a tooltip. */
  autoStatus?: Status;
}) {
  const { t } = useT();
  const overriddenTitle =
    autoStatus !== undefined && autoStatus !== status
      ? `${t('common.overridden')} · ${t('common.overridden.hint', { status: t(`status.${autoStatus}`) })}`
      : null;
  return (
    <span className="inline-flex items-center gap-1.5">
      <span
        className="chip inline-flex items-center rounded-full border px-2.5 py-0.5 text-xs font-semibold"
        style={statusStyle(status)}
      >
        {t(`status.${status}`)}
      </span>
      {overriddenTitle ? (
        <span
          tabIndex={0}
          role="img"
          aria-label={overriddenTitle}
          title={overriddenTitle}
          className="inline-flex h-5 w-5 items-center justify-center rounded-full"
          style={{ background: 'var(--color-override-bg)', color: 'var(--color-override-fg)' }}
        >
          <PencilLine size={12} />
        </span>
      ) : null}
    </span>
  );
}

const SOURCE_ICON: Record<Source, typeof Mail> = {
  gmail: Mail,
  gcal: Calendar,
  linkedin_export: FileArchive,
  manual: PencilLine,
  chat: MessageCircle,
  import: FileInput,
  system: FileInput,
};

export function SourceBadge({ source }: { source: Source }) {
  const { t } = useT();
  const Icon = SOURCE_ICON[source] ?? PencilLine;
  return (
    <span
      className="badge inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[11px]"
      style={{ background: 'var(--color-source-bg)', color: 'var(--color-source-fg)' }}
      aria-label={`${t('source.aria_prefix')}${t(`source.${source}`)}`}
    >
      <Icon size={11} style={{ color: sourceIconColor(source) }} />
      {t(`source.${source}`)}
    </span>
  );
}

/** Up to three badges, then "+N" with the rest named in the tooltip (components.md section 6). */
export function SourceBadges({ sources, max = 3 }: { sources: Source[]; max?: number }) {
  const { t } = useT();
  const shown = sources.slice(0, max);
  const rest = sources.slice(max);
  return (
    <span className="flex flex-wrap gap-1">
      {shown.map((s) => (
        <SourceBadge key={s} source={s} />
      ))}
      {rest.length ? (
        <Pill title={rest.map((s) => t(`source.${s}`)).join(', ')}>+{rest.length}</Pill>
      ) : null}
    </span>
  );
}

/** Source health, five states. Colour is never the only signal, so the label always shows. */
export function HealthPill({ health, hint }: { health: Health; hint?: string }) {
  const { t } = useT();
  const hollow = healthIsHollow(health);
  return (
    <span
      className="chip inline-flex items-center gap-1.5 rounded-full px-2 py-0.5 text-[11px] font-semibold whitespace-nowrap"
      style={healthStyle(health)}
      title={hint}
    >
      <span
        aria-hidden
        className="inline-block h-2 w-2 rounded-full"
        style={
          hollow
            ? { border: '1.5px solid currentColor' }
            : { background: 'currentColor' }
        }
      />
      {t(`health.${health}`)}
    </span>
  );
}
