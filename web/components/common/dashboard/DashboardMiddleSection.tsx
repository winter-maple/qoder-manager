'use client';

import type {ReactNode} from 'react';
import {Server} from 'lucide-react';
import {degradedCount, poolTotals, type GroupSlice} from '@/lib/account-status';
import {fmtNumber} from '@/lib/format';
import {useT} from '@/lib/i18n/provider';
import {cn} from '@/lib/utils';
import {Badge} from '@/components/ui/badge';

export interface DashboardMiddleSectionProps {
  realm: string;
  realmName: string;
  weekFailed: number;
  hasChartData: boolean;
  dailyFailed: boolean;
  callsChart: ReactNode;
  slices: GroupSlice[];
  multiGroup: boolean;
}

/** 仪表板中段 2:1 布局：近 14 日调用趋势图 + 反代上游状态面板 */
export function DashboardMiddleSection({
  realm,
  realmName,
  weekFailed,
  hasChartData,
  dailyFailed,
  callsChart,
  slices,
  multiGroup,
}: DashboardMiddleSectionProps) {
  const t = useT();

  return (
    <section className="grid grid-cols-1 gap-4 lg:grid-cols-3">
      <div className="rounded-[20px] bg-muted p-4 lg:col-span-2">
        <div className="mb-3 flex items-center justify-between">
          <div className="text-sm font-medium">{t('dashboard.trend14')}</div>
          <div className="text-[11px] text-muted-foreground">
            {weekFailed > 0
              ? t('dashboard.weekFailed', {n: fmtNumber(weekFailed), realm: realmName})
              : t('dashboard.requestsByRealm', {realm: realmName})}
          </div>
        </div>
        <div className="h-[220px] w-full">
          {hasChartData ? (
            callsChart
          ) : dailyFailed ? null : (
            <div className="grid h-full place-items-center text-xs text-muted-foreground">{t('dashboard.noCallData')}</div>
          )}
        </div>
      </div>

      <div className="rounded-[20px] bg-muted p-4">
        <div className="mb-3 flex items-center gap-2 text-sm font-medium">
          <Server className="h-4 w-4" />
          {t('dashboard.upstreamPanel')}
        </div>
        {slices.length ? (
          <div className="space-y-3">
            {slices.map((s, i) => (
              <div
                key={s.gid ?? 'default'}
                className={cn('space-y-3', i > 0 && multiGroup && 'border-t border-border pt-3')}
              >
                <UpstreamBlock slice={s} realm={realm} showName={multiGroup} />
              </div>
            ))}
          </div>
        ) : (
          <div className="grid h-[160px] place-items-center text-xs text-muted-foreground">{t('dashboard.noUpstreamStatus')}</div>
        )}
      </div>
    </section>
  );
}

/** 「反代上游」面板内单个分组的状态块 */
function UpstreamBlock({
  slice,
  realm,
  showName,
}: {
  slice: GroupSlice;
  realm: string;
  showName: boolean;
}) {
  const t = useT();
  const up = slice.upstream;
  if (!up) {
    return (
      <>
        <div className="flex items-center justify-between text-xs">
          <span className="text-muted-foreground">
            {showName ? slice.name : t('dashboard.connStatus')}
          </span>
        </div>
        <p className="text-[11px] text-muted-foreground">{t('dashboard.noUpstreamStatus')}</p>
      </>
    );
  }
  const pool = poolTotals(up, realm);
  const rows: [string, string | number][] = [
    [t('dashboard.healthyAccounts'), pool.known ? pool.healthy : '—'],
    [t('dashboard.cooling'), pool.known ? pool.cooling : '—'],
    [t('dashboard.degraded'), pool.known ? degradedCount(slice, realm) : '—'],
    [t('dashboard.disabled'), pool.known ? pool.disabled : '—'],
    [t('dashboard.stickySessions'), up.sticky_sessions ?? 0],
    [t('dashboard.redisMode'), up.redis_mode ?? '—'],
  ];
  return (
    <>
      <div className="flex items-center justify-between text-xs">
        <span className={showName ? 'truncate font-medium' : 'text-muted-foreground'}>
          {showName ? slice.name : t('dashboard.connStatus')}
        </span>
        {up.connected ? (
          <Badge variant="secondary" className="rounded-full text-emerald-600 dark:text-emerald-400">
            {t('dashboard.connected')}
          </Badge>
        ) : (
          <Badge variant="destructive" className="rounded-full">
            {t('dashboard.unavailable')}
          </Badge>
        )}
      </div>
      {rows.map(([k, v]) => (
        <div key={k} className="flex items-center justify-between text-xs">
          <span className="text-muted-foreground">{k}</span>
          <span className="font-medium tabular-nums">{String(v)}</span>
        </div>
      ))}
      {pool.globalOnly && !up.error && (
        <p className="text-[11px] text-muted-foreground">
          {t('dashboard.globalTotalsNote')}
        </p>
      )}
      {up.error && <p className="text-[11px] text-red-500">{up.error}</p>}
    </>
  );
}
