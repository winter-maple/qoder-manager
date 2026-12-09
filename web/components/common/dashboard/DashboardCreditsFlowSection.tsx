'use client';

import type {ReactNode} from 'react';
import {Coins} from 'lucide-react';
import type {CreditsChartType} from '@/lib/display-prefs';
import type {CreditsFlow} from '@/lib/types';
import {fmtNumber} from '@/lib/format';
import {useT} from '@/lib/i18n/provider';
import {Button} from '@/components/ui/button';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';

export interface DashboardCreditsFlowSectionProps {
  isRefreshing: boolean;
  flowChart: CreditsChartType;
  onChooseFlowChart: (v: CreditsChartType) => void;
  flowDays: string;
  onFlowDaysChange: (v: string) => void;
  flowFailed: boolean;
  hasFlowValue: boolean;
  flow: CreditsFlow;
  hasFlow: boolean;
  chartNode: ReactNode;
}

/** 仪表板积分收支（收入 / 支出 / 净增）统计与图表区块 */
export function DashboardCreditsFlowSection({
  isRefreshing,
  flowChart,
  onChooseFlowChart,
  flowDays,
  onFlowDaysChange,
  flowFailed,
  hasFlowValue,
  flow,
  hasFlow,
  chartNode,
}: DashboardCreditsFlowSectionProps) {
  const t = useT();

  return (
    <section className="rounded-[20px] bg-muted p-4" aria-busy={isRefreshing}>
      <div className="mb-3 flex flex-wrap items-center justify-between gap-x-3 gap-y-2">
        <div className="flex items-center gap-2 text-sm font-medium">
          <Coins className="h-4 w-4" />
          {t('dashboard.creditsFlowTitle')}
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <div
            className="flex items-center gap-0.5 rounded-full bg-background p-0.5"
            role="group"
            aria-label={t('dashboard.creditsFlowTitle')}
          >
            <Button
              type="button"
              size="sm"
              variant={flowChart === 'bar' ? 'secondary' : 'ghost'}
              className="h-7 rounded-full px-3 text-xs"
              aria-pressed={flowChart === 'bar'}
              onClick={() => onChooseFlowChart('bar')}
            >
              {t('dashboard.chartBar')}
            </Button>
            <Button
              type="button"
              size="sm"
              variant={flowChart === 'line' ? 'secondary' : 'ghost'}
              className="h-7 rounded-full px-3 text-xs"
              aria-pressed={flowChart === 'line'}
              onClick={() => onChooseFlowChart('line')}
            >
              {t('dashboard.chartLine')}
            </Button>
          </div>
          <Select value={flowDays} onValueChange={onFlowDaysChange}>
            <SelectTrigger
              className="h-8 w-[130px] rounded-full"
              aria-label={t('dashboard.creditsFlowTitle')}
            >
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value="1">{t('stats.today')}</SelectItem>
              <SelectItem value="3">{t('stats.last3')}</SelectItem>
              <SelectItem value="7">{t('stats.last7')}</SelectItem>
              <SelectItem value="15">{t('stats.last15')}</SelectItem>
              <SelectItem value="30">{t('stats.last30')}</SelectItem>
            </SelectContent>
          </Select>
        </div>
      </div>

      {flowFailed && !hasFlowValue ? (
        <div className="grid h-[120px] place-items-center text-xs text-muted-foreground">
          {t('dashboard.creditsFlowFailed')}
        </div>
      ) : (
        <>
          <div className="grid grid-cols-3 gap-3">
            <CreditFlowTile
              label={t('dashboard.income')}
              value={flow.total.income}
              tone="income"
              title={t('dashboard.creditsIncomeTip')}
            />
            <CreditFlowTile
              label={t('dashboard.expense')}
              value={flow.total.expense}
              tone="expense"
              title={t('dashboard.creditsExpenseTip')}
            />
            <CreditFlowTile
              label={t('dashboard.creditsNet')}
              value={flow.total.net}
              tone="net"
              title={t('dashboard.creditsNetTip')}
            />
          </div>

          <div className="mt-4 h-[220px] w-full">
            {hasFlow ? (
              chartNode
            ) : (
              <div className="grid h-full place-items-center text-xs text-muted-foreground">
                {t('dashboard.creditsFlowEmpty')}
              </div>
            )}
          </div>
        </>
      )}
    </section>
  );
}

/** 积分收支小卡片：收入绿、支出红，净增按正负取色 */
function CreditFlowTile({
  label,
  value,
  tone,
  title,
}: {
  label: string;
  value: number;
  tone: 'income' | 'expense' | 'net';
  title: string;
}) {
  const color =
    tone === 'income'
      ? 'text-emerald-600 dark:text-emerald-400'
      : tone === 'expense'
        ? 'text-red-600 dark:text-red-400'
        : value > 0
          ? 'text-emerald-600 dark:text-emerald-400'
          : value < 0
            ? 'text-red-600 dark:text-red-400'
            : 'text-gray-900 dark:text-gray-100';
  const sign = tone === 'expense' || (tone === 'net' && value < 0) ? '−' : '+';
  return (
    <div className="rounded-2xl bg-background/60 px-3 py-2.5" title={title}>
      <div className="text-[11px] text-muted-foreground">{label}</div>
      <div className={'mt-1 text-lg font-semibold tabular-nums ' + color}>
        {sign}
        {fmtNumber(Math.abs(value))}
      </div>
    </div>
  );
}
