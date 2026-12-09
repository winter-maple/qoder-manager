'use client';

import {
  Area,
  Bar,
  CartesianGrid,
  Cell,
  ComposedChart,
  Line,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts';
import {fmtCompact, fmtCredit, fmtNumber} from '@/lib/format';
import {useT} from '@/lib/i18n/provider';
import type {ChartPoint, ChartSpec} from '@/lib/usage-chart';

export function StatsTrendChart({
  data,
  spec,
}: {
  data: ChartPoint[];
  spec: ChartSpec;
}) {
  const t = useT();
  return (
    <ResponsiveContainer width="100%" height="100%">
      <ComposedChart data={data} margin={{top: 4, right: 8, bottom: 0, left: -8}} barCategoryGap="20%">
        <CartesianGrid strokeDasharray="3 3" stroke="var(--border)" vertical={false} />
        <XAxis
          dataKey="label"
          tickLine={false}
          axisLine={false}
          fontSize={11}
          stroke="var(--muted-foreground)"
          interval={Math.max(0, spec.tickEvery - 1)}
        />
        <YAxis
          yAxisId="tok"
          tickLine={false}
          axisLine={false}
          fontSize={11}
          stroke="var(--muted-foreground)"
          tickFormatter={(v) => fmtCompact(Number(v))}
        />
        <YAxis
          yAxisId="cnt"
          orientation="right"
          tickLine={false}
          axisLine={false}
          fontSize={11}
          stroke="var(--muted-foreground)"
          allowDecimals={false}
          width={40}
        />
        <YAxis yAxisId="cr" orientation="right" hide />
        <Tooltip
          cursor={{fill: 'var(--accent)'}}
          contentStyle={{
            background: 'var(--popover)',
            border: '1px solid var(--border)',
            borderRadius: 12,
            fontSize: 12,
          }}
          formatter={(value, name) => {
            const label = String(name);
            if (label === 'tokens') return [fmtNumber(Number(value)), 'Token'];
            if (label === 'failed') {
              return [fmtNumber(Number(value)), t('dashboard.failedRequests')];
            }
            if (label === 'success') {
              return [fmtNumber(Number(value)), t('stats.successRequests')];
            }
            if (label === 'credit') {
              return [fmtCredit(Number(value)), t('stats.creditSeries')];
            }
            return [fmtNumber(Number(value)), t('metric.requests')];
          }}
        />
        {spec.shape === 'bar' ? (
          <Bar
            yAxisId="tok"
            dataKey="tokens"
            name="tokens"
            fill="var(--chart-1)"
            radius={[4, 4, 0, 0]}
            maxBarSize={48}
          >
            {data.map((p) => (
              <Cell
                key={p.full}
                fill={p.isNow ? 'var(--chart-2)' : 'var(--chart-1)'}
              />
            ))}
          </Bar>
        ) : (
          <Area
            yAxisId="tok"
            type="monotone"
            dataKey="tokens"
            name="tokens"
            stroke="var(--chart-1)"
            fill="var(--chart-1)"
            fillOpacity={0.18}
            strokeWidth={2}
          />
        )}
        <Line
          yAxisId="cnt"
          type="monotone"
          dataKey="success"
          name="success"
          stroke="var(--chart-2)"
          strokeWidth={1.5}
          dot={false}
        />
        <Line
          yAxisId="cr"
          type="monotone"
          dataKey="credit"
          name="credit"
          stroke="var(--chart-4)"
          strokeWidth={1.5}
          strokeDasharray="5 3"
          dot={false}
        />
        <Line
          yAxisId="cnt"
          type="monotone"
          dataKey="failed"
          name="failed"
          stroke="var(--destructive)"
          strokeWidth={1.5}
          strokeDasharray="4 3"
          dot={false}
        />
      </ComposedChart>
    </ResponsiveContainer>
  );
}
