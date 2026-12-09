'use client';

import dynamic from 'next/dynamic';
import {useEffect, useMemo, useState} from 'react';
import {useHeartbeat} from '@/lib/use-heartbeat';
import {useAsyncAll} from '@/lib/use-async-data';
import {collectScopedExpiries} from '@/lib/dashboard-credits';
import {flowSeries, flowTop as niceFlowTop, flowBars as toFlowBars} from '@/lib/credits-flow-chart';
import {
  getCreditsChartType,
  getExpiryDailyGroup,
  groupExpiriesByDay,
  setCreditsChartType,
  type CreditsChartType,
} from '@/lib/display-prefs';
import {statsApi} from '@/lib/api';
import {useRealm} from '@/lib/realm-context';
import type {
  CreditsFlow,
  CreditsMeta,
  StatsSummary,
  UsagePoint,
} from '@/lib/types';
import {
  availabilityOf,
  interleave,
  partitionCredits,
  type AvailabilityTier,
  type GroupedAccount,
  type GroupSlice,
} from '@/lib/account-status';
import {PageHeader} from '@/components/common/layout/PageHeader';
import {AccountRiskWarnings} from '@/components/common/accounts/AccountRiskWarnings';
import {LoadError} from '@/components/common/states/LoadError';
import {SkeletonBar} from '@/components/common/states/SkeletonBar';
import {loadGroupCredits, loadPoolSnapshot} from '@/components/common/dashboard/dashboard-loaders';
import {DashboardKpiCards} from '@/components/common/dashboard/DashboardKpiCards';
import {DashboardMiddleSection} from '@/components/common/dashboard/DashboardMiddleSection';
import {DashboardCreditsFlowSection} from '@/components/common/dashboard/DashboardCreditsFlowSection';
import {
  DashboardHealthSnapshot,
  DashboardSkeleton,
} from '@/components/common/dashboard/DashboardHealthSnapshot';
import {useT} from '@/lib/i18n/provider';

const DashboardCallsAreaChart = dynamic(
  () => import('@/components/common/dashboard/DashboardCharts').then((m) => m.DashboardCallsAreaChart),
  {ssr: false, loading: () => <SkeletonBar className="h-[220px] w-full rounded-xl" />},
);
const DashboardCreditsFlowChart = dynamic(
  () => import('@/components/common/dashboard/DashboardCharts').then((m) => m.DashboardCreditsFlowChart),
  {ssr: false, loading: () => <SkeletonBar className="h-[220px] w-full rounded-xl" />},
);

const EMPTY_POINTS: UsagePoint[] = [];
const EMPTY_CREDITS: Record<string, CreditsMeta> = {};
const EMPTY_LIVE_CREDITS: Record<string, number> = {};
const EMPTY_SLICES: GroupSlice[] = [];
const EMPTY_FLOW: CreditsFlow = {
  days: 0,
  from: '',
  to: '',
  today: {income: 0, expense: 0, net: 0},
  week: {income: 0, expense: 0, net: 0},
  total: {income: 0, expense: 0, net: 0},
  daily: [],
};

export default function DashboardPage() {
  const {realm, label: realmName} = useRealm();
  const t = useT();

  const {values, errors, isInitialLoading, isInitialFailed, isRefreshing, reload} = useAsyncAll({
    pool: () => loadPoolSnapshot(),
    summary: () => statsApi.summary(realm),
    daily: () => statsApi.daily(14, realm),
  }, [realm], [], {cacheKey: 'dashboard:main'});

  // 实时积分独立取数线（issue #444），避免账号多时阻塞首屏渲染
  const creditsState = useAsyncAll({
    credits: () => loadGroupCredits(),
  }, [realm], [], {cacheKey: 'dashboard:credits'});

  const [flowDays, setFlowDays] = useState('1');
  const [flowChart, setFlowChart] = useState<CreditsChartType>('bar');
  const [dailyGroup, setDailyGroup] = useState(false);

  // 首帧按默认值渲染、挂载后读 localStorage 偏好，避免 SSR hydration 不一致
  useEffect(() => {
    setFlowChart(getCreditsChartType());
    setDailyGroup(getExpiryDailyGroup());
  }, []);

  const chooseFlowChart = (v: CreditsChartType) => {
    setFlowChart(v);
    setCreditsChartType(v);
  };

  const flowState = useAsyncAll({
    flow: () => statsApi.creditsFlow(Number(flowDays) || 1, realm),
  }, [realm, flowDays], [], {cacheKey: 'dashboard:flow'});

  const rawFlow = flowState.values.flow;
  const flow: CreditsFlow =
    rawFlow && rawFlow.total && Array.isArray(rawFlow.daily) ? rawFlow : EMPTY_FLOW;
  const flowFailed = 'flow' in flowState.errors;
  const hasFlow = flow.total.income > 0 || flow.total.expense > 0;
  const {points: flowPoints, byHour: flowByHour} = flowSeries(flow);
  const flowBars = useMemo(() => toFlowBars(flowPoints), [flowPoints]);
  const flowTop = useMemo(() => niceFlowTop(flowPoints), [flowPoints]);

  const slices: GroupSlice[] = values.pool ?? EMPTY_SLICES;
  const summary: StatsSummary | null = values.summary ?? null;
  const daily: UsagePoint[] = values.daily ?? EMPTY_POINTS;

  const poolFailed = 'pool' in errors;
  const failedGroups = slices.filter((s) => s.error);
  const multiGroup = slices.length > 1;

  const liveCredits = useMemo(() => {
    const raw = creditsState.values.credits?.credits;
    if (!raw) return EMPTY_LIVE_CREDITS;
    return Object.fromEntries(
      Object.entries(raw).filter(([, v]) => typeof v === 'number') as [string, number][],
    );
  }, [creditsState.values.credits]);
  const creditsMeta: Record<string, CreditsMeta> =
    creditsState.values.credits?.meta ?? EMPTY_CREDITS;
  const creditsPending = creditsState.isInitialLoading;

  useHeartbeat(() => {
    reload();
    creditsState.reload();
    flowState.reload();
  }, 30000);

  const partialFailed = Object.keys(errors).length > 0
    || Object.keys(creditsState.errors).length > 0;
  const refreshing = isRefreshing || creditsState.isRefreshing;

  const scopedSlices = useMemo(
    () => slices.map((s) => ({
      ...s,
      accounts: s.accounts.filter((a) => (a.realm ?? 'cn') === realm),
    })),
    [slices, realm],
  );
  const scoped: GroupedAccount[] = useMemo(
    () => scopedSlices.flatMap((s) => s.accounts),
    [scopedSlices],
  );
  const snapshot = useMemo(() => interleave(scopedSlices).slice(0, 9), [scopedSlices]);

  const availability = useMemo(() => {
    const counts: Record<AvailabilityTier, number> = {
      disabled: 0, disabledByPanel: 0, manualDisabled: 0, needsRelogin: 0, riskPaused: 0,
      expired: 0, unknown: 0, cooling: 0,
      neverSucceeded: 0, notLoaded: 0, online: 0,
    };
    for (const a of scoped) counts[availabilityOf(a)] += 1;
    return counts;
  }, [scoped]);

  const unusable = availability.notLoaded + availability.disabled
    + availability.neverSucceeded + availability.cooling
    + availability.needsRelogin;
  const valid = scoped.filter(
    (a) => !a.is_expired && availabilityOf(a) !== 'needsRelogin',
  ).length;
  const expiring = scoped.filter((a) => a.remain_seconds > 0 && a.remain_seconds < 3600).length;

  const credOf = (a: {uid: string; credits?: number | null}) => liveCredits[a.uid] ?? a.credits;
  const creditsKnown = scoped.filter((a) => typeof credOf(a) === 'number');
  const creditTotals = useMemo(() => partitionCredits(scoped, liveCredits), [scoped, liveCredits]);
  const dedicatedTotal = useMemo(
    () =>
      creditTotals.usableAccounts.reduce(
        (sum, a) => sum + (creditsMeta[a.uid]?.dedicated_credits ?? a.dedicated_credits ?? 0),
        0,
      ),
    [creditTotals, creditsMeta],
  );
  const creditsLow = creditTotals.usableAccounts.filter(
    (a) => typeof credOf(a) === 'number' && (credOf(a) || 0) < 200,
  ).length;
  const scopedExpiries = useMemo(
    () => collectScopedExpiries(creditTotals.usableAccounts, creditsMeta),
    [creditTotals, creditsMeta],
  );
  const nextExpiry = scopedExpiries[0] ?? null;
  const expiryUrgent = !!nextExpiry && nextExpiry.at - Date.now() / 1000 < 7 * 86400;
  const expiryShown = useMemo(
    () => (dailyGroup
      ? groupExpiriesByDay(scopedExpiries)
      : (nextExpiry ? [nextExpiry] : [])),
    [dailyGroup, scopedExpiries, nextExpiry],
  );

  const chartData = daily.map((d) => ({
    day: d.day.slice(5),
    requests: d.requests,
    tokens: d.prompt_tokens + d.completion_tokens,
    failed: d.failed ?? 0,
  }));

  const todayFailed =
    (summary?.failures?.today_4xx ?? 0) + (summary?.failures?.today_5xx ?? 0);
  const weekFailed =
    (summary?.failures?.week_4xx ?? 0) + (summary?.failures?.week_5xx ?? 0);

  const header = (
    <PageHeader
      title={t('dashboard.title')}
      description={t('dashboard.description', {realm: realmName})}
    />
  );

  if (isInitialFailed || isInitialLoading) {
    return (
      <div className="flex flex-col gap-4 md:gap-6">
        {header}
        {isInitialFailed ? <LoadError variant="page" onRetry={reload} /> : <DashboardSkeleton />}
      </div>
    );
  }

  return (
    <div className="flex flex-col gap-4 md:gap-6" aria-busy={refreshing}>
      {header}
      <AccountRiskWarnings allGroups activeOnly hideLowPriority />

      {multiGroup && (
        <p className="px-1 text-[11px] leading-4 text-muted-foreground">
          {t('dashboard.scopeAllGroups', {n: slices.length})}
        </p>
      )}

      {(poolFailed || failedGroups.length > 0 || partialFailed) && (
        <LoadError
          message={
            poolFailed
              ? t('dashboard.accountsLoadFailed')
              : failedGroups.length > 0
                ? t('dashboard.groupsPartial', {n: failedGroups.length})
                : t('state.partialFailed')
          }
          onRetry={() => {
            reload();
            creditsState.reload();
          }}
        />
      )}

      <DashboardKpiCards
        realmName={realmName}
        poolFailed={poolFailed}
        totalAccounts={scoped.length}
        valid={valid}
        unusable={unusable}
        expiring={expiring}
        creditsPending={creditsPending}
        creditsKnownCount={creditsKnown.length}
        creditsLow={creditsLow}
        creditTotals={creditTotals}
        dedicatedTotal={dedicatedTotal}
        expiryShown={expiryShown}
        expiryUrgent={expiryUrgent}
        dailyGroup={dailyGroup}
        summary={summary}
        todayFailed={todayFailed}
      />

      <DashboardMiddleSection
        realm={realm}
        realmName={realmName}
        weekFailed={weekFailed}
        hasChartData={chartData.length > 0}
        dailyFailed={'daily' in errors}
        callsChart={<DashboardCallsAreaChart data={chartData} />}
        slices={slices}
        multiGroup={multiGroup}
      />

      <DashboardCreditsFlowSection
        isRefreshing={flowState.isRefreshing}
        flowChart={flowChart}
        onChooseFlowChart={chooseFlowChart}
        flowDays={flowDays}
        onFlowDaysChange={setFlowDays}
        flowFailed={flowFailed}
        hasFlowValue={Boolean(flowState.values.flow)}
        flow={flow}
        hasFlow={hasFlow}
        chartNode={(
          <DashboardCreditsFlowChart
            chartType={flowChart}
            flowPoints={flowPoints}
            flowBars={flowBars}
            flowByHour={flowByHour}
            flowTop={flowTop}
          />
        )}
      />

      <DashboardHealthSnapshot
        scoped={scoped}
        snapshot={snapshot}
        availability={availability}
        liveCredits={liveCredits}
        multiGroup={multiGroup}
        poolFailed={poolFailed}
      />
    </div>
  );
}
