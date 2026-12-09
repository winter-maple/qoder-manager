'use client';

import {useId, useMemo} from 'react';
import {
  Area,
  AreaChart,
  CartesianGrid,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts';
import {fmtCredit, fmtNumber} from '@/lib/format';
import {useT} from '@/lib/i18n/provider';
import {
  fmtCcsTokens,
  fmtDisplayUsd,
  fmtHitRate,
  metricChartAxisTick,
  metricValueOf,
  overviewTickInterval,
} from '@/lib/stats-overview';
import type {StatsMetricKey, StatsOverviewPoint} from '@/lib/types';

const METRIC_STROKE: Record<StatsMetricKey, string> = {
  cost: '#38bdf8',
  requests: '#a78bfa',
  tokens: '#22d3ee',
  cache_hit_rate: '#34d399',
};

interface ChartRow extends StatsOverviewPoint {
  metricValue: number;
}

export interface StatsOverviewChartProps {
  series: StatsOverviewPoint[];
  granularity: 'hour' | 'day';
  activeMetric: StatsMetricKey;
}

export function StatsOverviewChart({
  series,
  granularity,
  activeMetric,
}: StatsOverviewChartProps) {
  const t = useT();
  const gradId = useId().replace(/:/g, '');
  const stroke = METRIC_STROKE[activeMetric];

  const data = useMemo<ChartRow[]>(
    () =>
      series.map((pt) => ({
        ...pt,
        metricValue: metricValueOf(pt, activeMetric),
      })),
    [series, activeMetric],
  );

  const tickInterval = overviewTickInterval(data.length, granularity);

  return (
    <div className="h-[196px] w-full">
      <ResponsiveContainer width="100%" height="100%">
        <AreaChart data={data} margin={{top: 8, right: 12, bottom: 2, left: -6}}>
          <defs>
            <linearGradient id={`ccs-area-${gradId}`} x1="0" y1="0" x2="0" y2="1">
              <stop offset="0%" stopColor={stroke} stopOpacity={0.34} />
              <stop offset="85%" stopColor={stroke} stopOpacity={0.04} />
              <stop offset="100%" stopColor={stroke} stopOpacity={0} />
            </linearGradient>
          </defs>
          <CartesianGrid
            vertical={false}
            stroke="var(--border)"
            strokeOpacity={0.55}
          />
          <XAxis
            dataKey="label"
            tickLine={false}
            axisLine={false}
            fontSize={11}
            stroke="var(--muted-foreground)"
            interval={tickInterval}
            dy={6}
          />
          <YAxis
            tickLine={false}
            axisLine={false}
            fontSize={11}
            stroke="var(--muted-foreground)"
            tickFormatter={(v) => metricChartAxisTick(Number(v), activeMetric)}
            domain={activeMetric === 'cache_hit_rate' ? [0, 100] : ['auto', 'auto']}
            width={48}
          />
          <Tooltip
            cursor={{stroke: stroke, strokeOpacity: 0.45, strokeWidth: 1}}
            content={({active, payload}) => {
              if (!active || !payload || !payload.length) return null;
              const row = payload[0]?.payload as ChartRow | undefined;
              if (!row) return null;
              return (
                <div className="min-w-[180px] rounded-xl border border-border/80 bg-popover/95 px-3 py-2.5 text-xs text-popover-foreground shadow-lg backdrop-blur-md">
                  <div className="mb-1.5 font-mono text-[11px] font-medium text-muted-foreground">
                    {row.full}
                  </div>
                  <div className="space-y-1 tabular-nums">
                    <div className="flex items-center justify-between gap-4">
                      <span className="text-muted-foreground">{t('stats.ccsTotalCost')}</span>
                      <span className="font-semibold text-foreground">{fmtDisplayUsd(row.cost)}</span>
                    </div>
                    <div className="flex items-center justify-between gap-4">
                      <span className="text-muted-foreground">{t('stats.ccsTotalRequests')}</span>
                      <span className="font-medium text-foreground">
                        {fmtNumber(row.requests)}
                        {row.failed > 0 ? (
                          <span className="ml-1 text-amber-500">
                            (+{fmtNumber(row.failed)} {t('stats.ccsFailedShort')})
                          </span>
                        ) : null}
                      </span>
                    </div>
                    <div className="flex items-center justify-between gap-4">
                      <span className="text-muted-foreground">Tokens</span>
                      <span className="font-medium text-foreground">{fmtCcsTokens(row.tokens)}</span>
                    </div>
                    <div className="flex items-center justify-between gap-4">
                      <span className="text-muted-foreground">{t('stats.ccsCacheHitRate')}</span>
                      <span className="font-medium text-foreground">{fmtHitRate(row.cache_hit_rate)}</span>
                    </div>
                    {row.credit > 0 && (
                      <div className="flex items-center justify-between gap-4">
                        <span className="text-muted-foreground">{t('stats.ccsActualCredit')}</span>
                        <span className="font-medium text-foreground">{fmtCredit(row.credit)}</span>
                      </div>
                    )}
                  </div>
                </div>
              );
            }}
          />
          <Area
            type="monotone"
            dataKey="metricValue"
            stroke={stroke}
            strokeWidth={2}
            fill={`url(#ccs-area-${gradId})`}
            isAnimationActive={false}
            activeDot={{r: 4, fill: stroke, stroke: 'var(--card)', strokeWidth: 2}}
          />
        </AreaChart>
      </ResponsiveContainer>
    </div>
  );
}
