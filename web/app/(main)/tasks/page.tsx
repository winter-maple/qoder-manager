'use client';

import {useState} from 'react';
import {
  CalendarCheck,
  Clock,
  Gift,
  History,
  Loader2,
  Play,
  Power,
  RefreshCw,
  ScrollText,
  Sparkles,
} from 'lucide-react';
import {useAsyncAll} from '@/lib/use-async-data';
import {useHeartbeat} from '@/lib/use-heartbeat';
import {useRealm} from '@/lib/realm-context';
import {useI18n, type TFn} from '@/lib/i18n/provider';
import {translateBackendMessage} from '@/lib/i18n/tasklog';
import {accountApi, qoderApi, errText} from '@/lib/api';
import {classifyCheckinAllResult, summarizeActivityStats} from '@/lib/checkin-feedback';
import {fmtDateTimeMarked, fmtNumber} from '@/lib/format';
import {notify} from '@/lib/toast';
import {PageHeader} from '@/components/common/layout/PageHeader';
import {PageSectionTabs} from '@/components/common/layout/PageSectionTabs';
import {StatCard} from '@/components/common/layout/StatCard';
import {LoadError} from '@/components/common/states/LoadError';
import {SkeletonBar} from '@/components/common/states/SkeletonBar';
import {Button} from '@/components/ui/button';
import {Badge} from '@/components/ui/badge';
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table';

interface ActivityRow {
  at?: number;
  ts?: number;
  iso?: string;
  kind?: string;
  source?: string;
  ok?: boolean;
  uid?: string;
  nickname?: string;
  realm?: string;
  amount?: number;
  outcome?: string;
  detail?: string;
}

interface CampaignTaskRow {
  task_code?: string;
  name?: string;
  description?: string;
  status?: string;
  reward_credit?: number;
  reward_text?: string;
  jump_url?: string;
}

interface ClaimedCodeRow {
  nickname?: string;
  campaign?: string;
  code?: string;
}

function campaignStatusBadge(status: string | undefined, t: TFn): {label: string; className: string} {
  if (status === 'completed') {
    return {
      label: t('tasks.statusClaimable'),
      className: 'bg-emerald-500/15 text-emerald-600 dark:text-emerald-400 border-emerald-500/30',
    };
  }
  if (status === 'claimed') {
    return {
      label: t('tasks.statusClaimed'),
      className: 'bg-secondary text-muted-foreground border-border/60',
    };
  }
  return {
    label: t('tasks.statusUnavailable'),
    className: 'bg-amber-500/15 text-amber-600 dark:text-amber-400 border-amber-500/30',
  };
}

export default function TasksPage() {
  const {realm, label: realmName} = useRealm();
  const {t, tp} = useI18n();
  const [busy, setBusy] = useState<string | null>(null);
  const [logTab, setLogTab] = useState<'scheduler' | 'gateway'>('scheduler');

  const {values, errors, isInitialLoading, isInitialFailed, isRefreshing, reload} = useAsyncAll({
    qoder: () => qoderApi.tasksView(realm),
    runtimeLogs: () => accountApi.upstreamLogs(120),
  }, [realm], [], {cacheKey: 'tasks:view'});

  useHeartbeat(reload, 60000);

  const scheduler = (values.qoder?.scheduler ?? {}) as Record<string, unknown>;
  const view = (values.qoder?.view ?? {}) as Record<string, unknown>;
  const cycle = values.qoder?.cycle;
  const activity = ((values.qoder?.activity ?? []) as ActivityRow[]);
  const runtimeLines = values.runtimeLogs?.lines ?? [];
  const schedulerLogs = Array.isArray(scheduler.logs)
    ? (scheduler.logs as unknown[]).map((line) => String(line))
    : [];
  const schedEnabled = Boolean(scheduler.enabled);

  const stats = summarizeActivityStats(activity);
  const taskAccounts = Array.isArray(view.accounts) ? (view.accounts as Record<string, unknown>[]) : [];
  const viewTasks = Array.isArray(view.tasks) ? (view.tasks as CampaignTaskRow[]) : [];
  const viewMsg = typeof view.msg === 'string' ? view.msg : '';
  const summaryObj = (view.summary && typeof view.summary === 'object')
    ? (view.summary as Record<string, unknown>)
    : {};
  const claimedCodes = Array.isArray(summaryObj.codes)
    ? (summaryObj.codes as ClaimedCodeRow[])
    : [];

  const nextWindowNote = String(cycle?.next_available_note || '').trim();
  const nextWindowShort = nextWindowNote.replace(/（UTC\+8）|\(UTC\+8\)/g, '').trim() || '10:00';
  const checkinScheduleStr = String(scheduler.checkin_times || '10:05,21:00');
  const nextRunRaw = String(scheduler.next_run_time || scheduler.next_run || '').trim();
  const nextRunStr = nextRunRaw ? tp(nextRunRaw) : '';

  const statsHintParts = [
    t('tasks.statClaimed', {n: fmtNumber(stats.claimed)}),
    t('tasks.statAlready', {n: fmtNumber(stats.already)}),
  ];
  if (stats.noCredit > 0) statsHintParts.push(t('tasks.statNoCredit', {n: fmtNumber(stats.noCredit)}));
  statsHintParts.push(t('tasks.statFailed', {n: fmtNumber(stats.failed)}));

  const effectiveLogTab = logTab === 'scheduler' && schedulerLogs.length === 0 && runtimeLines.length > 0
    ? 'gateway'
    : logTab;
  const activeLogs = effectiveLogTab === 'scheduler' ? schedulerLogs : runtimeLines;

  async function runAction(kind: 'checkin' | 'travel' | 'trigger' | 'toggle') {
    setBusy(kind);
    try {
      if (kind === 'checkin') {
        const res = await qoderApi.runAllTasks(realm);
        const fb = classifyCheckinAllResult(res, {t, translateMessage: translateBackendMessage});
        notify[fb.level](fb.title, fb.description);
      } else if (kind === 'travel') {
        const res = await qoderApi.runTravel(realm);
        const rows = res.results || [];
        const claimed = Number(res.claimed ?? rows.filter((r) => Number(r.earned_credit || 0) > 0).length);
        const already = Number(res.already ?? rows.filter((r) => Boolean(r.already)).length);
        const failed = Number(res.failed ?? rows.filter((r) => !r.ok).length);
        const added = Number(res.credit_added ?? 0);
        if (rows.length === 0) {
          notify.info(t('tasks.proNoAccounts'), t('tasks.proNoAccountsDesc', {realm: realmName}));
        } else if (claimed > 0) {
          notify.ok(t('tasks.proClaimOk'), t('tasks.proClaimOkDesc', {claimed, added}));
        } else if (failed > 0) {
          notify.err(t('tasks.proClaimFail'), t('tasks.proClaimFailDesc', {failed, total: rows.length}));
        } else if (already > 0) {
          notify.info(t('tasks.proClaimAlready'), t('tasks.proClaimAlreadyDesc', {already}));
        } else {
          notify.warn(t('tasks.proClaimNone'), t('tasks.proClaimNoneDesc', {total: rows.length}));
        }
      } else if (kind === 'trigger') {
        const res = await qoderApi.triggerScheduler();
        if (res.ok === false) {
          notify.warn(
            t('tasks.triggerNotStarted'),
            res.message ? translateBackendMessage(res.message) : t('tasks.triggerNotStartedFallback'),
          );
        } else {
          notify.ok(t('tasks.triggerOk'), res.message ? translateBackendMessage(res.message) : undefined);
        }
      } else {
        const want = !schedEnabled;
        const res = await qoderApi.toggleScheduler(want);
        const actual = Boolean(res.enabled);
        if (actual !== want) {
          notify.warn(t('tasks.schedNotRunning'), t('tasks.schedNotRunningDesc'));
        } else {
          notify.ok(actual ? t('tasks.schedEnabled') : t('tasks.schedPaused'));
        }
      }
      await reload();
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setBusy(null);
    }
  }

  const header = (
    <>
      <PageHeader
        title={t('tasks.qoderTitle')}
        description={t('tasks.qoderDesc', {realm: realmName})}
        actions={
          <>
            <Button
              size="sm"
              className="rounded-full"
              disabled={busy !== null}
              onClick={() => void runAction('checkin')}
            >
              {busy === 'checkin' ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <CalendarCheck className="h-3.5 w-3.5" />}
              {t('tasks.btnCheckinAll')}
            </Button>
            <Button
              variant="outline"
              size="sm"
              className="rounded-full"
              disabled={busy !== null}
              onClick={() => void runAction('travel')}
            >
              {busy === 'travel' ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Gift className="h-3.5 w-3.5" />}
              {t('tasks.btnClaimPro')}
            </Button>
            <Button
              variant="outline"
              size="sm"
              className="rounded-full"
              disabled={busy !== null}
              onClick={() => void runAction('trigger')}
            >
              {busy === 'trigger' ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Play className="h-3.5 w-3.5" />}
              {t('tasks.btnTrigger')}
            </Button>
            <Button
              variant="outline"
              size="sm"
              className="rounded-full"
              disabled={busy !== null}
              onClick={() => void runAction('toggle')}
            >
              <Power className="h-3.5 w-3.5" />
              {schedEnabled ? t('tasks.btnPauseSched') : t('tasks.btnStartSched')}
            </Button>
            <Button variant="ghost" size="icon" className="h-8 w-8 rounded-full" onClick={() => void reload()} aria-label={t('common.refresh')}>
              <RefreshCw className={`h-3.5 w-3.5 ${isRefreshing ? 'animate-spin' : ''}`} />
            </Button>
          </>
        }
      />
      <PageSectionTabs />
    </>
  );

  if (isInitialFailed || isInitialLoading) {
    return (
      <div className="flex flex-col gap-4 md:gap-6">
        {header}
        {isInitialFailed ? (
          <LoadError variant="page" onRetry={reload} />
        ) : (
          <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
            {Array.from({length: 4}, (_, i) => (
              <div key={i} className="h-24 rounded-[20px] bg-muted p-4">
                <SkeletonBar className="h-3 w-20" />
                <SkeletonBar className="mt-3 h-6 w-24" />
              </div>
            ))}
          </div>
        )}
      </div>
    );
  }

  return (
    <div className="flex flex-col gap-4 md:gap-6" aria-busy={isRefreshing}>
      {header}
      {Object.keys(errors).length > 0 && <LoadError message={t('state.partialFailed')} onRetry={reload} />}

      <section className="grid grid-cols-2 gap-3 lg:grid-cols-4 md:gap-4">
        <StatCard
          label={t('tasks.statScheduler')}
          value={schedEnabled ? t('tasks.statSchedulerRunning') : t('tasks.statSchedulerPaused')}
          hint={
            nextRunStr
              ? t('tasks.statSchedulerNextHint', {next: nextRunStr, schedule: checkinScheduleStr})
              : t('tasks.statSchedulerScheduleHint', {schedule: checkinScheduleStr})
          }
          icon={Power}
          tone={schedEnabled ? 'success' : 'warning'}
        />
        <StatCard
          label={t('tasks.statActivity30d')}
          value={fmtNumber(stats.total)}
          hint={statsHintParts.join(' · ')}
          icon={History}
          tone="info"
        />
        <StatCard
          label={t('tasks.statEarnedTotal')}
          value={`+${fmtNumber(stats.earnedTotal)}`}
          hint={t('tasks.statEarnedHint')}
          icon={CalendarCheck}
          tone="warning"
        />
        <StatCard
          label={t('tasks.statNextWindow')}
          value={nextWindowShort}
          hint={t('tasks.statNextWindowHint', {realm: realmName, n: fmtNumber(taskAccounts.length)})}
          icon={Clock}
          tone="accent"
        />
      </section>

      <section className="overflow-hidden rounded-[20px] bg-muted">
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border/60 px-4 py-3">
          <div className="flex items-center gap-2 text-sm font-medium">
            <Sparkles className="h-4 w-4" />
            {t('tasks.campaignsTitle')}
          </div>
          <span className="text-[11px] text-muted-foreground">
            {cycle?.cycle_date ? t('tasks.cycleDatePrefix', {date: cycle.cycle_date}) : ''}
            {nextWindowNote ? t('tasks.nextRefreshNote', {note: nextWindowNote}) : t('tasks.dailyRefreshDefault')}
          </span>
        </div>
        <div className="p-4">
          {viewTasks.length === 0 ? (
            <div className="text-xs leading-5 text-muted-foreground">
              {viewMsg ? translateBackendMessage(viewMsg) : t('tasks.noCampaigns', {realm: realmName})}
            </div>
          ) : (
            <div className="grid grid-cols-1 gap-2.5 md:grid-cols-2">
              {viewTasks.map((task, idx) => {
                const badge = campaignStatusBadge(task.status, t);
                const rewardBadge = task.reward_credit && task.reward_credit > 0
                  ? `+${fmtNumber(task.reward_credit)} Credits`
                  : (task.reward_text ? translateBackendMessage(task.reward_text) : '');
                return (
                  <div
                    key={task.task_code || idx}
                    className="flex flex-col gap-1.5 rounded-2xl border border-border/50 bg-background/50 px-3.5 py-2.5"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="flex min-w-0 items-center gap-2">
                        <span className="truncate text-xs font-medium text-foreground">
                          {task.name ? translateBackendMessage(task.name) : (task.task_code || t('tasks.campaignDefaultName'))}
                        </span>
                        {rewardBadge && (
                          <Badge variant="secondary" className="rounded-full text-[10px] tabular-nums">
                            {rewardBadge}
                          </Badge>
                        )}
                      </div>
                      <span className={`rounded-full border px-2 py-0.5 text-[10px] font-medium ${badge.className}`}>
                        {badge.label}
                      </span>
                    </div>
                    {task.description && (
                      <p className="text-[11px] leading-4 text-muted-foreground">
                        {translateBackendMessage(task.description)}
                      </p>
                    )}
                  </div>
                );
              })}
            </div>
          )}
          {claimedCodes.length > 0 && (
            <div className="mt-3 flex flex-wrap items-center gap-2 border-t border-border/50 pt-2.5 text-[11px] text-muted-foreground">
              <span>{t('tasks.claimedCodesLabel')}</span>
              {claimedCodes.map((item, idx) => (
                <Badge key={idx} variant="secondary" className="rounded-full font-mono text-[10px]">
                  {[item.nickname, item.code].filter(Boolean).join(' · ')}
                </Badge>
              ))}
            </div>
          )}
        </div>
      </section>

      <section className="grid grid-cols-1 gap-4 lg:grid-cols-5">
        <div className="overflow-hidden rounded-[20px] bg-muted lg:col-span-3">
          <div className="flex items-center justify-between border-b border-border/60 px-4 py-3">
            <div className="flex items-center gap-2 text-sm font-medium">
              <History className="h-4 w-4" />
              {t('tasks.activityLogTitle')}
            </div>
            <span className="text-[11px] text-muted-foreground">{t('tasks.activityRecentCount', {n: activity.length})}</span>
          </div>
          <div className="max-h-[460px] overflow-auto">
            {activity.length === 0 ? (
              <div className="py-12 text-center text-xs text-muted-foreground">{t('tasks.activityEmpty')}</div>
            ) : (
              <Table>
                <TableHeader>
                  <TableRow className="border-b border-border/60 hover:bg-transparent">
                    <TableHead className="pl-4 text-[11px] text-muted-foreground">{t('tasks.colTime')}</TableHead>
                    <TableHead className="text-[11px] text-muted-foreground">{t('tasks.colAccount')}</TableHead>
                    <TableHead className="text-[11px] text-muted-foreground">{t('tasks.colAction')}</TableHead>
                    <TableHead className="text-[11px] text-muted-foreground">{t('tasks.colResult')}</TableHead>
                    <TableHead className="pr-4 text-[11px] text-muted-foreground">{t('tasks.colDetail')}</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {activity.map((row, idx) => {
                    const translatedDetail = row.detail ? translateBackendMessage(row.detail) : '';
                    return (
                    <TableRow key={idx} className="border-b border-border/40">
                      <TableCell className="pl-4 text-xs tabular-nums text-muted-foreground">
                        {fmtDateTimeMarked(row.at || row.ts)}
                      </TableCell>
                      <TableCell className="text-xs">
                        {row.nickname || row.uid?.slice(0, 8) || '—'}
                      </TableCell>
                      <TableCell className="text-xs">
                        <div className="inline-flex items-center gap-1">
                          <Badge variant="secondary" className="rounded-full text-[10px]">
                            {row.kind ? tp(row.kind) : t('tasks.kindCheckin')}
                          </Badge>
                          {row.source === 'scheduler' && (
                            <Badge variant="outline" className="rounded-full px-1.5 text-[10px] text-muted-foreground">
                              {t('tasks.badgeAuto')}
                            </Badge>
                          )}
                        </div>
                      </TableCell>
                      <TableCell className="text-xs">
                        {!row.ok ? (
                          <span className="text-red-500">{t('tasks.resultFailed')}</span>
                        ) : (Number(row.amount || 0) > 0) ? (
                          <span className="text-emerald-600 dark:text-emerald-400">
                            +{row.amount}
                          </span>
                        ) : (row.outcome === 'already_claimed' || row.outcome === 'already' || row.outcome === 'blocked') ? (
                          <span className="text-muted-foreground">{t('tasks.resultAlready')}</span>
                        ) : (row.outcome === 'no_credit' || row.outcome === 'not_available') ? (
                          <span className="text-amber-600 dark:text-amber-400">
                            {row.outcome === 'not_available' ? t('tasks.resultNotAvailable') : t('tasks.resultNoCredit')}
                          </span>
                        ) : (
                          <span className="text-emerald-600 dark:text-emerald-400">{t('tasks.resultSuccess')}</span>
                        )}
                      </TableCell>
                      <TableCell className="max-w-[260px] truncate pr-4 text-xs text-muted-foreground" title={translatedDetail || row.detail}>
                        {translatedDetail || row.outcome || '—'}
                      </TableCell>
                    </TableRow>
                    );
                  })}
                </TableBody>
              </Table>
            )}
          </div>
        </div>

        <div className="flex flex-col overflow-hidden rounded-[20px] bg-muted lg:col-span-2">
          <div className="flex items-center justify-between gap-2 border-b border-border/60 px-4 py-3">
            <div className="flex items-center gap-2 text-sm font-medium">
              <ScrollText className="h-4 w-4" />
              {effectiveLogTab === 'scheduler' ? t('tasks.schedulerLogsTitle') : t('tasks.gatewayLogsTitle')}
            </div>
            <div className="inline-flex items-center gap-1 rounded-full bg-background/60 p-0.5 text-[11px]">
              <button
                type="button"
                className={`rounded-full px-2 py-0.5 transition ${
                  effectiveLogTab === 'scheduler'
                    ? 'bg-muted font-medium text-foreground shadow-xs'
                    : 'text-muted-foreground hover:text-foreground'
                }`}
                onClick={() => setLogTab('scheduler')}
              >
                {t('tasks.tabSchedulerLogs', {n: schedulerLogs.length})}
              </button>
              <button
                type="button"
                className={`rounded-full px-2 py-0.5 transition ${
                  effectiveLogTab === 'gateway'
                    ? 'bg-muted font-medium text-foreground shadow-xs'
                    : 'text-muted-foreground hover:text-foreground'
                }`}
                onClick={() => setLogTab('gateway')}
              >
                {t('tasks.tabGatewayLogs', {n: runtimeLines.length})}
              </button>
            </div>
          </div>
          <pre className="scroll-slim max-h-[460px] flex-1 overflow-auto p-3 font-mono text-[11px] leading-5 text-muted-foreground">
            {activeLogs.length ? activeLogs.join('\n') : t('tasks.noRuntimeLogs')}
          </pre>
        </div>
      </section>
    </div>
  );
}
