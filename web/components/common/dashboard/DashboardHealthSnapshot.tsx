'use client';

import Link from 'next/link';
import {ChevronRight, Users} from 'lucide-react';
import {
  accountKey,
  availabilityClass,
  availabilityLabelKey,
  availabilityOf,
  availabilityTitleKey,
  type AvailabilityTier,
  type GroupedAccount,
} from '@/lib/account-status';
import {expiryBarPercent, expiryVisual, fmtNumber, fmtRemain} from '@/lib/format';
import {useT} from '@/lib/i18n/provider';
import {EmptyState} from '@/components/common/layout/EmptyState';
import {SkeletonBar} from '@/components/common/states/SkeletonBar';
import {Button} from '@/components/ui/button';

const TIER_ORDER: AvailabilityTier[] = [
  'online',
  'notLoaded',
  'cooling',
  'neverSucceeded',
  'needsRelogin',
  'disabled',
  'expired',
  'unknown',
];

export interface DashboardHealthSnapshotProps {
  scoped: GroupedAccount[];
  snapshot: GroupedAccount[];
  availability: Record<AvailabilityTier, number>;
  liveCredits: Record<string, number>;
  multiGroup: boolean;
  poolFailed: boolean;
}

/** 仪表板底部账号健康快照（跨分组交错取前 9 个 + 各档状态汇总） */
export function DashboardHealthSnapshot({
  scoped,
  snapshot,
  availability,
  liveCredits,
  multiGroup,
  poolFailed,
}: DashboardHealthSnapshotProps) {
  const t = useT();
  const credOf = (a: {uid: string; credits?: number | null}) => liveCredits[a.uid] ?? a.credits;

  return (
    <section className="rounded-[20px] bg-muted p-4">
      <div className="mb-3 flex flex-wrap items-center gap-x-3 gap-y-1">
        <span className="text-sm font-medium">{t('dashboard.healthSnapshot')}</span>
        {TIER_ORDER.filter((tier) => availability[tier] > 0).map((tier) => (
          <span
            key={tier}
            className={`text-[11px] tabular-nums ${availabilityClass(tier)}`}
            title={availabilityTitleKey(tier) ? t(availabilityTitleKey(tier)!) : undefined}
          >
            {t(availabilityLabelKey(tier, scoped.find((a) => availabilityOf(a) === tier)))}
            {' '}
            {availability[tier]}
          </span>
        ))}
        {scoped.length > 9 && (
          <Button asChild variant="ghost" size="sm" className="ml-auto rounded-full">
            <Link href="/accounts">
              {t('dashboard.viewAllAccounts')}
              <ChevronRight />
            </Link>
          </Button>
        )}
      </div>
      {snapshot.length ? (
        <div className="grid grid-cols-1 gap-2 sm:grid-cols-2 lg:grid-cols-3">
          {snapshot.map((a) => {
            const pct = expiryBarPercent(a.remain_seconds, a.ttl_seconds);
            const vis = expiryVisual(a.remain_seconds);
            const tier = availabilityOf(a);
            const statusLabel = t(availabilityLabelKey(tier, a));
            const titleKey = availabilityTitleKey(tier, a);
            const cred = credOf(a);
            return (
              <div key={accountKey(a)} className="rounded-2xl bg-background/60 p-3">
                <div className="flex items-center justify-between gap-2">
                  <span
                    className={
                      'min-w-0 truncate text-sm font-medium ' +
                      (tier === 'expired' ? 'text-muted-foreground' : '')
                    }
                  >
                    {a.nickname || a.uid}
                  </span>
                  {multiGroup && (
                    <span className="shrink-0 text-[11px] text-muted-foreground">
                      {a.group.name}
                    </span>
                  )}
                  <span
                    className={'shrink-0 text-[10px] font-medium ' + availabilityClass(tier)}
                    title={titleKey ? t(titleKey) : undefined}
                  >
                    {statusLabel}
                  </span>
                </div>
                <div className="mt-2 h-1.5 overflow-hidden rounded-full bg-border">
                  <div
                    className="h-full rounded-full transition-all"
                    style={{width: `${pct}%`, background: vis.barColor}}
                  />
                </div>
                <div className="mt-1.5 flex items-center justify-between gap-2">
                  <span className={'text-[11px] tabular-nums ' + vis.textClass} title={t('accounts.colExpiry')}>
                    {fmtRemain(a.remain_seconds)}
                  </span>
                  <span
                    className={
                      'text-[11px] font-medium tabular-nums ' +
                      (typeof cred !== 'number'
                        ? 'text-muted-foreground'
                        : cred <= 0
                          ? 'text-red-600 dark:text-red-400'
                          : cred < 200
                            ? 'text-amber-600 dark:text-amber-400'
                            : 'text-foreground')
                    }
                    title={t('metric.credits')}
                  >
                    {typeof cred === 'number'
                      ? t('metric.creditAmount', {n: fmtNumber(cred), count: Math.round(cred)})
                      : ''}
                  </span>
                </div>
              </div>
            );
          })}
        </div>
      ) : poolFailed ? null : (
        <EmptyState
          icon={Users}
          title={t('dashboard.noAccounts')}
          description={t('dashboard.noAccountsHint')}
          className="flex flex-col items-center justify-center py-12 text-center"
        />
      )}
    </section>
  );
}

function StatCardSkeleton() {
  return (
    <div className="min-h-[88px] rounded-[20px] bg-muted px-3.5 py-3 sm:min-h-[96px] sm:px-4">
      <div className="flex items-start justify-between gap-2">
        <SkeletonBar className="h-2.5 w-16" />
        <SkeletonBar className="h-6 w-6 rounded-full" />
      </div>
      <SkeletonBar className="mt-3 h-6 w-20" />
      <SkeletonBar className="mt-2 h-2.5 w-24" />
    </div>
  );
}

/** 仪表板首屏骨架：五张 KPI 卡片 + 趋势图/上游面板 + 健康快照 */
export function DashboardSkeleton() {
  return (
    <>
      <section className="grid grid-cols-2 gap-3 lg:grid-cols-5 md:gap-4">
        {Array.from({length: 5}, (_, i) => <StatCardSkeleton key={i} />)}
      </section>

      <section className="grid grid-cols-1 gap-4 lg:grid-cols-3">
        <div className="rounded-[20px] bg-muted p-4 lg:col-span-2">
          <div className="mb-3 flex items-center justify-between">
            <SkeletonBar className="h-3.5 w-28" />
            <SkeletonBar className="h-3 w-20" />
          </div>
          <SkeletonBar className="h-[220px] w-full rounded-2xl" />
        </div>
        <div className="rounded-[20px] bg-muted p-4">
          <SkeletonBar className="mb-3 h-3.5 w-20" />
          <div className="space-y-3">
            {Array.from({length: 6}, (_, i) => (
              <div key={i} className="flex items-center justify-between">
                <SkeletonBar className="h-2.5 w-16" />
                <SkeletonBar className="h-2.5 w-8" />
              </div>
            ))}
          </div>
        </div>
      </section>

      <section className="rounded-[20px] bg-muted p-4">
        <SkeletonBar className="mb-3 h-3.5 w-24" />
        <div className="grid grid-cols-1 gap-2 sm:grid-cols-2 lg:grid-cols-3">
          {Array.from({length: 6}, (_, i) => (
            <div key={i} className="rounded-2xl bg-background/60 p-3">
              <div className="flex items-center justify-between gap-2">
                <SkeletonBar className="h-3.5 w-20" />
                <SkeletonBar className="h-2.5 w-10" />
              </div>
              <SkeletonBar className="mt-2 h-1.5 w-full rounded-full" />
              <div className="mt-1.5 flex items-center justify-between gap-2">
                <SkeletonBar className="h-2.5 w-12" />
                <SkeletonBar className="h-2.5 w-10" />
              </div>
            </div>
          ))}
        </div>
      </section>
    </>
  );
}
