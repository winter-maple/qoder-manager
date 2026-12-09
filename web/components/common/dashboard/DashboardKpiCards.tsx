'use client';

import type {ReactNode} from 'react';
import {Activity, CircleCheck, Coins, TriangleAlert, Users} from 'lucide-react';
import type {partitionCredits} from '@/lib/account-status';
import type {CreditExpiry, StatsSummary} from '@/lib/types';
import {fmtCompact, fmtDateTime, fmtNumber} from '@/lib/format';
import {useT} from '@/lib/i18n/provider';
import {StatCard, type StatTone} from '@/components/common/layout/StatCard';
import {CreditCountdown} from '@/components/common/accounts/CreditCountdown';
import {SkeletonBar} from '@/components/common/states/SkeletonBar';

export interface DashboardKpiCardsProps {
  realmName: string;
  poolFailed: boolean;
  totalAccounts: number;
  valid: number;
  unusable: number;
  expiring: number;
  creditsPending: boolean;
  creditsKnownCount: number;
  creditsLow: number;
  creditTotals: ReturnType<typeof partitionCredits>;
  dedicatedTotal: number;
  expiryShown: CreditExpiry[];
  expiryUrgent: boolean;
  dailyGroup: boolean;
  summary: StatsSummary | null;
  todayFailed: number;
}

/** 仪表板顶部 5 张核心 KPI 指标卡片 */
export function DashboardKpiCards({
  realmName,
  poolFailed,
  totalAccounts,
  valid,
  unusable,
  expiring,
  creditsPending,
  creditsKnownCount,
  creditsLow,
  creditTotals,
  dedicatedTotal,
  expiryShown,
  expiryUrgent,
  dailyGroup,
  summary,
  todayFailed,
}: DashboardKpiCardsProps) {
  const t = useT();

  const acctCard = (
    value: ReactNode,
    hint: string | undefined,
    tone: StatTone,
    hintTone?: StatTone,
  ) => (poolFailed
    ? {value: '—' as ReactNode, hint: undefined, tone: 'neutral' as StatTone, hintTone: undefined}
    : {value, hint, tone, hintTone});

  return (
    <section className="grid grid-cols-2 gap-3 lg:grid-cols-5 md:gap-4">
      <StatCard
        label={t('dashboard.totalAccounts')}
        {...acctCard(
          fmtNumber(totalAccounts),
          t('dashboard.totalAccountsHint', {realm: realmName}),
          'neutral',
        )}
        icon={Users}
        delay={0}
      />
      <StatCard
        label={t('dashboard.valid')}
        {...acctCard(
          fmtNumber(valid),
          unusable > 0
            ? t('dashboard.unusable', {count: unusable, n: unusable})
            : valid === totalAccounts
              ? t('dashboard.allOk')
              : t('dashboard.abnormal', {count: totalAccounts - valid, n: totalAccounts - valid}),
          unusable > 0 ? 'warning' : 'success',
          unusable > 0 ? 'warning' : (valid === totalAccounts ? 'success' : 'warning'),
        )}
        icon={CircleCheck}
        delay={0.05}
      />
      <StatCard
        label={t('expiry.urgent')}
        {...acctCard(
          fmtNumber(expiring),
          expiring > 0 ? t('dashboard.needRefresh') : t('dashboard.noRisk'),
          expiring > 0 ? 'warning' : 'success',
          expiring > 0 ? 'warning' : 'neutral',
        )}
        icon={TriangleAlert}
        delay={0.1}
      />
      <StatCard
        label={t('dashboard.availableCredits')}
        {...acctCard(
          <span className="flex flex-col gap-1.5" title={t('dashboard.creditAvailabilityHint')}>
            {creditsPending ? (
              <>
                <SkeletonBar className="h-6 w-28" />
                <SkeletonBar className="h-2.5 w-36" />
              </>
            ) : (
              <>
                <span className="inline-flex flex-wrap items-baseline gap-1.5">
                  <span>{creditTotals.known ? fmtNumber(creditTotals.available) : '—'}</span>
                  {dedicatedTotal > 0 && (
                    <span
                      className="rounded-full bg-sky-500/15 px-1.5 py-0.5 text-[11px] font-medium leading-3 tracking-normal text-sky-600 dark:text-sky-400"
                      title={t('dashboard.dedicatedTitle')}
                    >
                      {t('dashboard.dedicatedBadge', {n: fmtNumber(dedicatedTotal)})}
                    </span>
                  )}
                  <CreditCountdown expiries={expiryShown} />
                </span>
                <span className="text-xs font-medium tracking-normal text-muted-foreground">
                  {t('dashboard.unavailableCredits')}: {creditTotals.known ? fmtNumber(creditTotals.unavailable) : '—'}
                </span>
                {creditTotals.unknown > 0 && (
                  <span className="text-[11px] font-normal tracking-normal text-muted-foreground">
                    {t('dashboard.creditsUnknown', {n: creditTotals.unknown})}
                  </span>
                )}
              </>
            )}
          </span>,
          creditsPending
            ? t('dashboard.creditsLoading')
            : !creditsKnownCount
              ? t('dashboard.waitingUpstream')
              : creditsLow > 0
                ? t('dashboard.creditsLow', {count: creditsLow, n: creditsLow})
                : expiryShown.length
                  ? t(dailyGroup ? 'dashboard.creditsExpiryDaily' : 'dashboard.creditsExpiry', {
                      time: fmtDateTime(expiryShown[0].at),
                      amount: fmtNumber(expiryShown[0].amount),
                    })
                  : t('dashboard.creditsCovered', {count: creditTotals.known, n: creditTotals.known}),
          creditsPending
            ? 'neutral'
            : !creditsKnownCount ? 'neutral' : creditsLow > 0 || expiryUrgent ? 'warning' : 'accent',
          creditsPending ? undefined : creditsLow > 0 || expiryUrgent ? 'warning' : undefined,
        )}
        icon={Coins}
        delay={0.15}
      />
      <StatCard
        label={t('dashboard.todayTokens')}
        value={fmtCompact(summary?.today_tokens)}
        hint={
          todayFailed > 0
            ? t('dashboard.todayFailed', {n: fmtNumber(todayFailed)})
            : t('dashboard.todayRequests', {
                n: fmtNumber(summary?.today_requests),
                realm: realmName,
              })
        }
        icon={Activity}
        tone={todayFailed > 0 ? 'warning' : 'info'}
        hintTone={todayFailed > 0 ? 'warning' : undefined}
        delay={0.2}
      />
    </section>
  );
}
