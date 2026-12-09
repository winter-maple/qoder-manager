'use client';

import {
  Area,
  AreaChart,
  Bar,
  CartesianGrid,
  ComposedChart,
  Legend,
  Line,
  LineChart,
  ReferenceLine,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts';
import {flowAxis} from '@/lib/credits-flow-chart';
import type {CreditsChartType} from '@/lib/display-prefs';
import {fmtCompact, fmtNumber} from '@/lib/format';
import {useT} from '@/lib/i18n/provider';
import type {CreditsFlowHourPoint, CreditsFlowPoint} from '@/lib/types';

export interface DashboardCallPoint {
  day: string;
  requests: number;
  failed: number;
}

export function DashboardCallsAreaChart({data}: {data: DashboardCallPoint[]}) {
  const t = useT();
  return (
    <ResponsiveContainer width="100%" height="100%">
      <AreaChart data={data} margin={{top: 4, right: 8, bottom: 0, left: 0}}>
        <defs>
          <linearGradient id="gReq" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="var(--chart-1)" stopOpacity={0.35} />
            <stop offset="100%" stopColor="var(--chart-1)" stopOpacity={0} />
          </linearGradient>
        </defs>
        <CartesianGrid strokeDasharray="3 3" stroke="var(--border)" vertical={false} />
        <XAxis dataKey="day" tickLine={false} axisLine={false} fontSize={11} stroke="var(--muted-foreground)" />
        <YAxis tickLine={false} axisLine={false} fontSize={11} stroke="var(--muted-foreground)" />
        <Tooltip
          contentStyle={{
            background: 'var(--popover)',
            border: '1px solid var(--border)',
            borderRadius: 12,
            fontSize: 12,
          }}
        />
        <Area
          type="monotone"
          dataKey="requests"
          name={t('metric.requests')}
          stroke="var(--chart-1)"
          fill="url(#gReq)"
          strokeWidth={2}
        />
        <Area
          type="monotone"
          dataKey="failed"
          name={t('dashboard.failedRequests')}
          stroke="var(--destructive)"
          fill="none"
          strokeWidth={1.5}
          strokeDasharray="4 3"
        />
      </AreaChart>
    </ResponsiveContainer>
  );
}

export type FlowBarPoint = (CreditsFlowPoint | CreditsFlowHourPoint) & {expenseDown: number};

export function DashboardCreditsFlowChart({
  chartType,
  flowPoints,
  flowBars,
  flowByHour,
  flowTop,
}: {
  chartType: CreditsChartType;
  flowPoints: (CreditsFlowPoint | CreditsFlowHourPoint)[];
  flowBars: FlowBarPoint[];
  flowByHour: boolean;
  flowTop: number;
}) {
  const t = useT();
  const flowXAxis = flowAxis(flowByHour);
  return (
    <ResponsiveContainer width="100%" height="100%">
      {chartType === 'bar' ? (
        <ComposedChart data={flowBars} margin={{top: 4, right: 4, bottom: 0, left: 0}}>
          <CartesianGrid strokeDasharray="3 3" stroke="var(--border)" vertical={false} />
          <XAxis
            dataKey={flowXAxis.dataKey}
            tickLine={false}
            axisLine={false}
            fontSize={11}
            stroke="var(--muted-foreground)"
            interval={flowXAxis.interval}
            tickFormatter={(v) => flowXAxis.format(v)}
          />
          <YAxis
            tickLine={false}
            axisLine={false}
            fontSize={11}
            stroke="var(--muted-foreground)"
            width={52}
            allowDecimals={false}
            domain={[-flowTop, flowTop]}
            tickFormatter={(v) => fmtCompact(Math.abs(Number(v)))}
          />
          <ReferenceLine y={0} stroke="var(--muted-foreground)" strokeWidth={1} />
          <Tooltip
            contentStyle={{
              background: 'var(--popover)',
              border: '1px solid var(--border)',
              borderRadius: 12,
              fontSize: 12,
            }}
            formatter={(value, name) => {
              const n = Number(value);
              const shown = name === t('dashboard.expense') ? Math.abs(n) : n;
              return [fmtNumber(shown), String(name)] as [string, string];
            }}
          />
          <Legend wrapperStyle={{fontSize: 11}} />
          <Bar
            dataKey="income"
            name={t('dashboard.income')}
            fill="var(--chart-2)"
            radius={[3, 3, 0, 0]}
            maxBarSize={22}
            minPointSize={2}
          />
          <Bar
            dataKey="expenseDown"
            name={t('dashboard.expense')}
            fill="var(--destructive)"
            radius={[0, 0, 3, 3]}
            maxBarSize={22}
            minPointSize={2}
          />
          <Line
            dataKey="net"
            name={t('dashboard.creditsNet')}
            stroke="var(--chart-3)"
            strokeWidth={2}
            dot={false}
          />
        </ComposedChart>
      ) : (
        <LineChart data={flowPoints} margin={{top: 4, right: 4, bottom: 0, left: 0}}>
          <CartesianGrid strokeDasharray="3 3" stroke="var(--border)" vertical={false} />
          <XAxis
            dataKey={flowXAxis.dataKey}
            tickLine={false}
            axisLine={false}
            fontSize={11}
            stroke="var(--muted-foreground)"
            interval={flowXAxis.interval}
            tickFormatter={(v) => flowXAxis.format(v)}
          />
          <YAxis
            tickLine={false}
            axisLine={false}
            fontSize={11}
            stroke="var(--muted-foreground)"
            width={52}
          />
          <Tooltip
            contentStyle={{
              background: 'var(--popover)',
              border: '1px solid var(--border)',
              borderRadius: 12,
              fontSize: 12,
            }}
            formatter={(value, name) => {
              const n = Number(value);
              return [fmtNumber(n), String(name)] as [string, string];
            }}
          />
          <Legend wrapperStyle={{fontSize: 11}} />
          <Line
            type="monotone"
            dataKey="income"
            name={t('dashboard.income')}
            stroke="var(--chart-2)"
            strokeWidth={2}
            dot={false}
          />
          <Line
            type="monotone"
            dataKey="expense"
            name={t('dashboard.expense')}
            stroke="var(--destructive)"
            strokeWidth={2}
            dot={false}
          />
        </LineChart>
      )}
    </ResponsiveContainer>
  );
}
