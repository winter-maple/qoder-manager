'use client';

import dynamic from 'next/dynamic';
import {useCallback, useEffect, useMemo, useState} from 'react';
import {AlertTriangle, BarChart3, RefreshCw, RotateCcw, Wrench} from 'lucide-react';
import {ConfirmDialog} from '@/components/common/layout/ConfirmDialog';
import {LogDetailDrawer} from '@/components/common/logs/LogDetailDrawer';
import {LoadError} from '@/components/common/states/LoadError';
import {SkeletonBar} from '@/components/common/states/SkeletonBar';
import {MetricToggletip} from '@/components/common/stats/MetricToggletip';
import {StatsDataTabs, type StatsDataTabKey} from '@/components/common/stats/StatsDataTabs';
import {StatsFilterBar} from '@/components/common/stats/StatsFilterBar';
import {StatsHeroCard} from '@/components/common/stats/StatsHeroCard';
import {Button} from '@/components/ui/button';
import {errText, logApi, statsApi} from '@/lib/api';
import {useAuth} from '@/lib/auth-context';
import {fmtAgo, fmtNumber} from '@/lib/format';
import {useT} from '@/lib/i18n/provider';
import {useRealm} from '@/lib/realm-context';
import {notify} from '@/lib/toast';
import type {RequestLog, StatsMetricKey, StatsOverview} from '@/lib/types';
import {todayKeyLocal, yesterdayKeyLocal} from '@/lib/usage-chart';
import {useAsyncAll} from '@/lib/use-async-data';
import {useHeartbeat} from '@/lib/use-heartbeat';
import {cn} from '@/lib/utils';

const RealtimeStatsStrip = dynamic(
  () => import('@/components/common/layout/RealtimeStatsStrip').then((m) => m.RealtimeStatsStrip),
  {ssr: false, loading: () => <SkeletonBar className="h-[112px] w-full rounded-[20px]" />},
);

const LOGS_PAGE_SIZE = 25;

function localDateOffset(deltaDays: number): string {
  const d = new Date();
  d.setDate(d.getDate() + deltaDays);
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}

function usageHealthDetail(
  health: {detail?: string; logs_today?: number},
  t: (key: string, params?: Record<string, string>) => string,
): string {
  const n = health.logs_today;
  if (typeof n === 'number' && n > 0) {
    return t('stats.usageHealthDetail', {n: fmtNumber(n)});
  }
  return health.detail || '';
}

export default function StatsPage() {
  const {isAdmin} = useAuth();
  const {realm, label: realmName} = useRealm();
  const t = useT();

  const [days, setDays] = useState('1');
  const [customStart, setCustomStart] = useState('');
  const [customEnd, setCustomEnd] = useState('');
  const [channel, setChannel] = useState('');
  const [model, setModel] = useState('');
  const [account, setAccount] = useState('');
  const [keyId, setKeyId] = useState('');

  const [activeMetric, setActiveMetric] = useState<StatsMetricKey>('cost');
  const [activeTab, setActiveTab] = useState<StatsDataTabKey>('logs');
  const [statusFilter, setStatusFilter] = useState('');
  const [logsPage, setLogsPage] = useState(1);
  const [detailLog, setDetailLog] = useState<RequestLog | null>(null);
  const [lastSyncedAt, setLastSyncedAt] = useState<number | null>(null);
  const [syncTick, setSyncTick] = useState(0);

  const todayKey = todayKeyLocal();
  const yesterdayKey = yesterdayKeyLocal();

  // Compute aligned calendar window for both /api/stats/overview and /api/logs
  const windowSpec = useMemo(() => {
    if (days === '0') {
      return {
        overviewDays: 0,
        start: undefined as string | undefined,
        end: undefined as string | undefined,
        logStart: undefined as string | undefined,
        logEnd: undefined as string | undefined,
        realtimeDays: 30,
        singleDay: false,
      };
    }
    if (days === 'yesterday') {
      return {
        overviewDays: 1,
        start: yesterdayKey,
        end: yesterdayKey,
        logStart: yesterdayKey,
        logEnd: yesterdayKey,
        realtimeDays: 1,
        singleDay: true,
      };
    }
    if (days === 'custom' && customStart && customEnd) {
      const s = customStart <= customEnd ? customStart : customEnd;
      const e = customStart <= customEnd ? customEnd : customStart;
      const a = Date.parse(s);
      const b = Date.parse(e);
      const span =
        Number.isFinite(a) && Number.isFinite(b)
          ? Math.min(3650, Math.max(1, Math.round(Math.abs(b - a) / 86400000) + 1))
          : 30;
      return {
        overviewDays: span,
        start: s,
        end: e,
        logStart: s,
        logEnd: e,
        realtimeDays: Math.min(365, span),
        singleDay: s === e,
      };
    }
    const n = Math.max(1, Number(days) || 1);
    const startKey = localDateOffset(-(n - 1));
    return {
      overviewDays: n,
      start: undefined as string | undefined,
      end: undefined as string | undefined,
      logStart: startKey,
      logEnd: todayKey,
      realtimeDays: Math.min(365, n),
      singleDay: n === 1,
    };
  }, [days, customStart, customEnd, todayKey, yesterdayKey]);

  // Reset logs page whenever any global or status filter changes
  useEffect(() => {
    setLogsPage(1);
  }, [realm, days, customStart, customEnd, channel, model, account, keyId, statusFilter]);

  // 1. Overview (KPIs, series, facets, breakdowns)
  const {
    values: ovValues,
    errors: ovErrors,
    isInitialLoading: ovInitialLoading,
    isInitialFailed: ovInitialFailed,
    isRefreshing: ovRefreshing,
    reload: reloadOverview,
  } = useAsyncAll(
    {
      overview: async () => {
        const res = await statsApi.overview({
          days: windowSpec.overviewDays,
          realm,
          start: windowSpec.start,
          end: windowSpec.end,
          channel: channel || undefined,
          model: model || undefined,
          account: account || undefined,
          key_id: keyId || undefined,
        });
        setLastSyncedAt(Date.now());
        return res;
      },
    },
    [realm, days, customStart, customEnd, channel, model, account, keyId],
    [],
    {cacheKey: 'stats:overview'},
  );

  // 2. Request logs table (isolated so pagination/status filter never flickers KPIs/chart)
  const {
    values: logValues,
    isInitialLoading: logsInitialLoading,
    isRefreshing: logsRefreshing,
    reload: reloadLogs,
  } = useAsyncAll(
    {
      page: () =>
        logApi.list({
          page: logsPage,
          size: LOGS_PAGE_SIZE,
          realm,
          start: windowSpec.logStart,
          end: windowSpec.logEnd,
          channel: channel || undefined,
          model: model || undefined,
          model_exact: model ? 1 : undefined,
          account: account || undefined,
          key_id: keyId || undefined,
          status: statusFilter || undefined,
        }),
    },
    [],
    [
      realm,
      days,
      customStart,
      customEnd,
      channel,
      model,
      account,
      keyId,
      statusFilter,
      logsPage,
    ],
    {cacheKey: 'stats:logs'},
  );

  const reloadAll = useCallback(() => {
    reloadOverview();
    reloadLogs();
  }, [reloadOverview, reloadLogs]);

  useHeartbeat(reloadAll, 60000);

  // Tick relative sync label every 15s while page stays open
  useEffect(() => {
    const id = window.setInterval(() => setSyncTick((x) => x + 1), 15000);
    return () => window.clearInterval(id);
  }, []);

  const overview: StatsOverview | null = ovValues.overview ?? null;
  const logsData = logValues.page;
  const logs = logsData?.items ?? [];
  const logsTotal = logsData?.total ?? 0;
  const syncing = ovRefreshing || logsRefreshing;

  const syncLabel = useMemo(() => {
    void syncTick;
    if (syncing) return t('stats.ccsSyncing');
    if (!lastSyncedAt) return t('common.refresh');
    if (Date.now() - lastSyncedAt < 15000) return t('stats.ccsJustSynced');
    return t('stats.ccsSyncedAgo', {ago: fmtAgo(lastSyncedAt)});
  }, [syncTick, syncing, lastSyncedAt, t]);

  const header = (
    <div className="flex flex-wrap items-center justify-between gap-3">
      <div className="flex items-center gap-2">
        <BarChart3 className="h-5 w-5 text-muted-foreground" aria-hidden="true" />
        <h1 className="text-xl font-semibold tracking-tight text-foreground">
          {t('stats.title')}
        </h1>
        <MetricToggletip
          label={t('stats.ccsPageHelpAria')}
          content={t('stats.description', {realm: realmName})}
        />
      </div>

      <div className="flex flex-wrap items-center gap-2">
        <Button
          type="button"
          variant="outline"
          size="sm"
          onClick={reloadAll}
          disabled={syncing}
          className="h-8 gap-1.5 rounded-lg border-border/70 bg-card px-2.5 text-xs font-medium text-muted-foreground hover:text-foreground"
        >
          <RefreshCw
            className={cn('h-3.5 w-3.5', syncing && 'animate-spin')}
            aria-hidden="true"
          />
          <span>{syncLabel}</span>
        </Button>

        {isAdmin && (
          <ConfirmDialog
            title={t('stats.repairTitle')}
            description={t('stats.repairDesc')}
            confirmText={t('stats.repairStart')}
            onConfirm={async () => {
              try {
                const r = await statsApi.repairUsage();
                if (r.repaired > 0) {
                  notify.ok(
                    t('stats.repaired'),
                    t('stats.repairedDetail', {
                      requests: fmtNumber(r.requests),
                      tokens: fmtNumber(r.tokens),
                    }),
                  );
                } else {
                  notify.info(t('stats.nothingToRepair'), t('stats.nothingToRepairDesc'));
                }
                reloadAll();
              } catch (e) {
                notify.err(errText(e));
              }
            }}
            trigger={
              <Button variant="outline" size="sm" className="h-8 gap-1.5 rounded-lg text-xs">
                <Wrench className="h-3.5 w-3.5" aria-hidden="true" />
                <span>{t('stats.repairButton')}</span>
              </Button>
            }
          />
        )}

        {isAdmin && (
          <ConfirmDialog
            title={t('stats.rebuildTitle')}
            description={t('stats.rebuildDesc')}
            confirmText={t('stats.rebuildStart')}
            destructive
            onConfirm={async () => {
              try {
                const r = await statsApi.rebuildUsage();
                const delta = r.tokens_delta;
                notify.ok(
                  t('stats.rebuilt'),
                  t('stats.rebuiltDetail', {
                    before: fmtNumber(r.rows_before),
                    after: fmtNumber(r.rows_after),
                  }) +
                    (delta !== 0
                      ? t('stats.rebuiltDetailTokens', {
                          delta: `${delta > 0 ? '+' : ''}${fmtNumber(delta)}`,
                        })
                      : t('stats.rebuiltDetailSame')),
                );
                reloadAll();
              } catch (e) {
                notify.err(errText(e));
              }
            }}
            trigger={
              <Button
                variant="outline"
                size="sm"
                className="h-8 gap-1.5 rounded-lg text-xs text-amber-600 dark:text-amber-400"
              >
                <RotateCcw className="h-3.5 w-3.5" aria-hidden="true" />
                <span>{t('stats.rebuildButton')}</span>
              </Button>
            }
          />
        )}
      </div>
    </div>
  );

  if (ovInitialFailed && !overview) {
    return (
      <div className="space-y-4">
        {header}
        <LoadError message={errText(ovErrors.overview)} onRetry={reloadAll} />
      </div>
    );
  }

  return (
    <div className="space-y-4">
      {header}

      {/* CC Switch-style unified filter strip */}
      <StatsFilterBar
        days={days}
        onDaysChange={setDays}
        customStart={customStart}
        customEnd={customEnd}
        onCustomStartChange={setCustomStart}
        onCustomEndChange={setCustomEnd}
        todayKey={todayKey}
        channel={channel}
        onChannelChange={setChannel}
        model={model}
        onModelChange={setModel}
        account={account}
        onAccountChange={setAccount}
        keyId={keyId}
        onKeyIdChange={setKeyId}
        facets={overview?.facets}
      />

      {/* Usage health warning banner if abnormal */}
      {overview?.usage_health && !overview.usage_health.ok && (
        <div
          role="alert"
          className="flex items-start gap-2.5 rounded-xl border border-amber-500/40 bg-amber-500/10 px-4 py-3 text-xs text-amber-700 dark:text-amber-300"
        >
          <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
          <div className="space-y-0.5">
            <div className="font-semibold">{t('stats.usageHealthTitle')}</div>
            <div>{usageHealthDetail(overview.usage_health, t)}</div>
          </div>
        </div>
      )}

      {/* Preserved 3-card realtime concurrency / RPM / 3-min strip */}
      <RealtimeStatsStrip days={windowSpec.realtimeDays} />

      {/* CC Switch-style unified Hero KPI + Collapsible sub-row + Linked Smooth Area Chart */}
      <StatsHeroCard
        overview={overview}
        loading={ovInitialLoading}
        activeMetric={activeMetric}
        onMetricChange={setActiveMetric}
      />

      {/* CC Switch-style bottom tabbed dense data table (Logs / Models / Accounts / Keys) */}
      <StatsDataTabs
        activeTab={activeTab}
        onTabChange={setActiveTab}
        singleDay={windowSpec.singleDay}
        logs={logs}
        logsTotal={logsTotal}
        logsPage={logsPage}
        logsPageSize={LOGS_PAGE_SIZE}
        logsLoading={logsInitialLoading || logsRefreshing}
        statusFilter={statusFilter}
        onStatusFilterChange={setStatusFilter}
        onLogsPageChange={setLogsPage}
        onSelectLog={setDetailLog}
        byModel={overview?.by_model ?? []}
        byAccount={overview?.by_account ?? []}
        byKey={overview?.by_key ?? []}
        overviewLoading={ovInitialLoading}
        activeModel={model}
        activeAccount={account}
        activeKeyId={keyId}
        onToggleModel={setModel}
        onToggleAccount={setAccount}
        onToggleKey={setKeyId}
      />

      {/* Reused request log detail drawer */}
      <LogDetailDrawer detail={detailLog} onClose={() => setDetailLog(null)} />
    </div>
  );
}
