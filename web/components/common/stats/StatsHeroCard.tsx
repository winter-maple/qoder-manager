'use client';

import dynamic from 'next/dynamic';
import Link from 'next/link';
import {useRef, useState, type KeyboardEvent} from 'react';
import {ChevronUp} from 'lucide-react';
import {AnimatePresence, motion} from 'motion/react';
import {SkeletonBar} from '@/components/common/states/SkeletonBar';
import {MetricToggletip} from './MetricToggletip';
import {fmtCredit, fmtNumber} from '@/lib/format';
import {useT} from '@/lib/i18n/provider';
import {
  fmtCcsTokens,
  fmtDisplayUsd,
  fmtExactUsd,
  fmtHitRate,
} from '@/lib/stats-overview';
import type {StatsMetricKey, StatsOverview} from '@/lib/types';
import {cn} from '@/lib/utils';

const StatsOverviewChart = dynamic(
  () => import('./StatsOverviewChart').then((m) => m.StatsOverviewChart),
  {
    ssr: false,
    loading: () => <SkeletonBar className="h-[196px] w-full rounded-xl" />,
  },
);

const METRIC_ORDER: StatsMetricKey[] = ['cost', 'requests', 'tokens', 'cache_hit_rate'];
const TAB_SPRING = {type: 'spring' as const, bounce: 0, duration: 0.28};

export interface StatsHeroCardProps {
  overview: StatsOverview | null;
  loading?: boolean;
  activeMetric: StatsMetricKey;
  onMetricChange: (metric: StatsMetricKey) => void;
}

export function StatsHeroCard({
  overview,
  loading,
  activeMetric,
  onMetricChange,
}: StatsHeroCardProps) {
  const t = useT();
  const [subExpanded, setSubExpanded] = useState(true);
  const tabRefs = useRef<Array<HTMLButtonElement | null>>([]);

  const summary = overview?.summary;
  const granularity = overview?.granularity ?? 'hour';
  const series = overview?.series ?? [];
  const exactUsd = fmtExactUsd(summary?.cost);

  const focusTab = (idx: number) => {
    const next = (idx + METRIC_ORDER.length) % METRIC_ORDER.length;
    onMetricChange(METRIC_ORDER[next]);
    tabRefs.current[next]?.focus();
  };

  const handleTabKeyDown = (e: KeyboardEvent<HTMLButtonElement>, idx: number) => {
    if (e.key === 'ArrowRight') {
      e.preventDefault();
      focusTab(idx + 1);
    } else if (e.key === 'ArrowLeft') {
      e.preventDefault();
      focusTab(idx - 1);
    } else if (e.key === 'Home') {
      e.preventDefault();
      focusTab(0);
    } else if (e.key === 'End') {
      e.preventDefault();
      focusTab(METRIC_ORDER.length - 1);
    }
  };

  const metricChartLabel = (() => {
    const granLabel =
      granularity === 'hour' ? t('stats.ccsByHour') : t('stats.ccsByDay');
    if (activeMetric === 'cost') return `${t('stats.ccsMetricCost')} · ${granLabel}`;
    if (activeMetric === 'requests') return `${t('stats.ccsMetricRequests')} · ${granLabel}`;
    if (activeMetric === 'tokens') return `Tokens · ${granLabel}`;
    return `${t('stats.ccsCacheHitRate')} · ${granLabel}`;
  })();

  const kpis: Array<{
    key: StatsMetricKey;
    label: string;
    value: string;
    pill?: string | null;
    subnote?: string | null;
    help?: string;
    helpLabel?: string;
  }> = [
    {
      key: 'cost',
      label: t('stats.ccsTotalCost'),
      value: summary ? fmtDisplayUsd(summary.cost) : '—',
      pill: exactUsd,
      subnote:
        summary && summary.unpriced_requests > 0
          ? t('stats.costUnpriced', {n: fmtNumber(summary.unpriced_requests)})
          : null,
    },
    {
      key: 'requests',
      label: t('stats.ccsTotalRequests'),
      value: summary ? fmtNumber(summary.requests) : '—',
      subnote:
        summary && summary.failed > 0
          ? t('stats.ccsFailedCount', {n: fmtNumber(summary.failed)})
          : null,
    },
    {
      key: 'tokens',
      label: t('stats.ccsRealTokens'),
      value: summary ? fmtCcsTokens(summary.total_tokens) : '—',
      help: t('stats.ccsRealTokensHelp'),
      helpLabel: t('stats.ccsRealTokensHelpAria'),
    },
    {
      key: 'cache_hit_rate',
      label: t('stats.ccsCacheHitRate'),
      value: summary ? fmtHitRate(summary.cache_hit_rate) : '—',
      help: t('stats.ccsCacheHitHelp'),
      helpLabel: t('stats.ccsCacheHitHelpAria'),
    },
  ];

  return (
    <section className="overflow-hidden rounded-[20px] border border-border/70 bg-card shadow-xs">
      {/* Row 1: 4 selectable hero KPI tabs */}
      <div
        role="tablist"
        aria-label={t('stats.ccsMetricTabsAria')}
        className="grid grid-cols-2 border-b border-border/60 lg:grid-cols-4"
      >
        {kpis.map((item, idx) => {
          const active = activeMetric === item.key;
          const labelId = `stats-kpi-label-${item.key}`;
          return (
            <div
              key={item.key}
              className={cn(
                'relative px-5 pt-4 pb-3.5',
                idx % 2 === 1 && 'border-l border-border/40 lg:border-l-0',
                idx >= 2 && 'border-t border-border/40 lg:border-t-0',
                idx > 0 && 'lg:border-l lg:border-border/40',
              )}
            >
              <button
                ref={(el) => {
                  tabRefs.current[idx] = el;
                }}
                type="button"
                role="tab"
                id={`stats-kpi-tab-${item.key}`}
                aria-selected={active}
                aria-labelledby={labelId}
                aria-controls="stats-hero-chart-panel"
                tabIndex={active ? 0 : -1}
                onClick={() => onMetricChange(item.key)}
                onKeyDown={(e) => handleTabKeyDown(e, idx)}
                className="absolute inset-0 cursor-pointer transition-colors hover:bg-muted/20 focus-visible:z-20 focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-ring"
              />
              {active && (
                <motion.span
                  layoutId="stats-hero-underline"
                  transition={TAB_SPRING}
                  aria-hidden="true"
                  className="pointer-events-none absolute inset-x-0 bottom-0 z-10 border-b-2 border-foreground"
                />
              )}
              <div className="pointer-events-none relative z-10 flex items-center gap-1.5 text-xs text-muted-foreground">
                <span id={labelId}>{item.label}</span>
                {item.help && (
                  <MetricToggletip
                    label={item.helpLabel ?? item.label}
                    content={item.help}
                    className="pointer-events-auto"
                  />
                )}
              </div>
              <div className="pointer-events-none relative z-10 mt-1.5 flex flex-wrap items-baseline gap-2">
                {loading && !overview ? (
                  <SkeletonBar className="h-7 w-24 rounded-md" />
                ) : (
                  <>
                    <span className="text-2xl font-semibold tracking-tight text-foreground tabular-nums">
                      {item.value}
                    </span>
                    {item.pill && (
                      <span className="rounded-full border border-border/70 bg-muted/60 px-2 py-0.5 font-mono text-[11px] font-medium text-muted-foreground tabular-nums">
                        {item.pill}
                      </span>
                    )}
                  </>
                )}
              </div>
              {item.subnote && (
                <div className="pointer-events-none relative z-10 mt-1 text-[11px] text-amber-600 dark:text-amber-400 tabular-nums">
                  {item.subnote}
                </div>
              )}
            </div>
          );
        })}
      </div>

      {/* Row 2: Collapsible 4-column sub-metrics strip */}
      <AnimatePresence initial={false}>
        {subExpanded && (
          <motion.div
            key="submetrics"
            id="stats-submetrics-strip"
            initial={{height: 0, opacity: 0}}
            animate={{height: 'auto', opacity: 1}}
            exit={{height: 0, opacity: 0}}
            transition={{duration: 0.2, ease: [0.22, 1, 0.36, 1]}}
            className="overflow-hidden"
          >
            <div className="grid grid-cols-2 gap-y-3 bg-muted/15 px-5 py-3 lg:grid-cols-4">
              <div>
                <div className="text-[11px] text-muted-foreground">{t('stats.ccsNewInput')}</div>
                <div className="mt-1 text-sm font-semibold text-foreground tabular-nums">
                  {summary ? fmtCcsTokens(summary.new_input_tokens) : '—'}
                </div>
              </div>
              <div>
                <div className="text-[11px] text-muted-foreground">{t('stats.ccsOutput')}</div>
                <div className="mt-1 text-sm font-semibold text-foreground tabular-nums">
                  {summary ? fmtCcsTokens(summary.completion_tokens) : '—'}
                </div>
              </div>
              <div>
                <div className="text-[11px] text-muted-foreground">{t('stats.ccsActualCredit')}</div>
                <div className="mt-1 text-sm font-semibold text-foreground tabular-nums">
                  {summary ? fmtCredit(summary.credit) : '—'}
                </div>
              </div>
              <div>
                <div className="text-[11px] text-muted-foreground">{t('stats.ccsCacheHit')}</div>
                <div className="mt-1 text-sm font-semibold text-foreground tabular-nums">
                  {summary ? fmtCcsTokens(summary.cache_hit_tokens) : '—'}
                </div>
              </div>
            </div>
          </motion.div>
        )}
      </AnimatePresence>

      {/* Divider with centered circular collapse/expand chevron (matching CC Switch) */}
      <div className="relative flex items-center justify-center border-t border-border/60">
        <button
          type="button"
          onClick={() => setSubExpanded((v) => !v)}
          aria-expanded={subExpanded}
          aria-controls="stats-submetrics-strip"
          aria-label={subExpanded ? t('stats.ccsCollapseSub') : t('stats.ccsExpandSub')}
          className="absolute -top-3 z-10 inline-flex h-6 w-6 items-center justify-center rounded-full border border-border/70 bg-card text-muted-foreground shadow-2xs transition-colors hover:bg-muted hover:text-foreground focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring"
        >
          <ChevronUp
            className={cn(
              'h-3.5 w-3.5 transition-transform duration-150',
              !subExpanded && 'rotate-180',
            )}
            aria-hidden="true"
          />
        </button>
      </div>

      {/* Row 3: Linked smooth gradient area chart */}
      <div
        id="stats-hero-chart-panel"
        role="tabpanel"
        aria-labelledby={`stats-kpi-tab-${activeMetric}`}
        className="px-5 pt-4 pb-3"
      >
        <div className="mb-2 flex items-center justify-between gap-2">
          <span className="text-xs font-medium text-muted-foreground">
            {metricChartLabel}
          </span>
          {activeMetric === 'cost' && (
            <Link
              href="/settings/models"
              className="text-[11px] text-muted-foreground transition-colors hover:text-foreground hover:underline underline-offset-2"
            >
              {t('stats.costPriceLink')}
            </Link>
          )}
        </div>
        {loading && !overview ? (
          <SkeletonBar className="h-[196px] w-full rounded-xl" />
        ) : series.length === 0 ? (
          <div className="flex h-[196px] items-center justify-center text-xs text-muted-foreground">
            {t('stats.emptyTitle')}
          </div>
        ) : (
          <StatsOverviewChart
            series={series}
            granularity={granularity}
            activeMetric={activeMetric}
          />
        )}
      </div>
    </section>
  );
}
