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

function campaignStatusBadge(status?: string): {label: string; className: string} {
  if (status === 'completed') {
    return {
      label: '可领取',
      className: 'bg-emerald-500/15 text-emerald-600 dark:text-emerald-400 border-emerald-500/30',
    };
  }
  if (status === 'claimed') {
    return {
      label: '本轮已领',
      className: 'bg-secondary text-muted-foreground border-border/60',
    };
  }
  return {
    label: '暂不可领',
    className: 'bg-amber-500/15 text-amber-600 dark:text-amber-400 border-amber-500/30',
  };
}

export default function TasksPage() {
  const {realm, label: realmName} = useRealm();
  const [busy, setBusy] = useState<string | null>(null);
  const [logTab, setLogTab] = useState<'scheduler' | 'gateway'>('scheduler');

  const {values, errors, isInitialLoading, isInitialFailed, isRefreshing, reload} = useAsyncAll({
    qoder: () => qoderApi.tasksView(realm),
    runtimeLogs: () => accountApi.upstreamLogs(120),
  }, [realm]);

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
  const nextRunStr = String(scheduler.next_run_time || scheduler.next_run || '').trim();

  const statsHintParts = [`到账 ${fmtNumber(stats.claimed)}`, `已领 ${fmtNumber(stats.already)}`];
  if (stats.noCredit > 0) statsHintParts.push(`无新增 ${fmtNumber(stats.noCredit)}`);
  statsHintParts.push(`失败 ${fmtNumber(stats.failed)}`);

  const effectiveLogTab = logTab === 'scheduler' && schedulerLogs.length === 0 && runtimeLines.length > 0
    ? 'gateway'
    : logTab;
  const activeLogs = effectiveLogTab === 'scheduler' ? schedulerLogs : runtimeLines;

  async function runAction(kind: 'checkin' | 'travel' | 'trigger' | 'toggle') {
    setBusy(kind);
    try {
      if (kind === 'checkin') {
        const res = await qoderApi.runAllTasks(realm);
        const fb = classifyCheckinAllResult(res);
        notify[fb.level](fb.title, fb.description);
      } else if (kind === 'travel') {
        const res = await qoderApi.runTravel(realm);
        const rows = res.results || [];
        const claimed = Number(res.claimed ?? rows.filter((r) => Number(r.earned_credit || 0) > 0).length);
        const already = Number(res.already ?? rows.filter((r) => Boolean(r.already)).length);
        const failed = Number(res.failed ?? rows.filter((r) => !r.ok).length);
        const added = Number(res.credit_added ?? 0);
        if (rows.length === 0) {
          notify.info('暂无可领取福利包的账号', `当前 ${realmName} 没有可用账号`);
        } else if (claimed > 0) {
          notify.ok('Pro 福利包领取成功', `${claimed} 个账号共领取 +${added} Credits`);
        } else if (failed > 0) {
          notify.err('Pro 福利包领取失败', `${failed} / ${rows.length} 个账号请求失败`);
        } else if (already > 0) {
          notify.info('Pro 福利包本轮已领取', `${already} 个账号已领过`);
        } else {
          notify.warn('当前暂无可领取的 Pro 福利包', `${rows.length} 个账号均无可用福利包`);
        }
      } else if (kind === 'trigger') {
        const res = await qoderApi.triggerScheduler();
        if (res.ok === false) {
          notify.warn('暂未触发巡检', res.message || '已有巡检在执行或调度器未运行');
        } else {
          notify.ok('已触发一次后台巡检与保活', res.message);
        }
      } else {
        const want = !schedEnabled;
        const res = await qoderApi.toggleScheduler(want);
        const actual = Boolean(res.enabled);
        if (actual !== want) {
          notify.warn('定时调度器未运行', '当前后台调度器未初始化');
        } else {
          notify.ok(actual ? '定时调度器已开启' : '定时调度器已暂停');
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
        title="任务与定时调度"
        description={`管理 ${realmName} 每日签到、活动积分领取、Token 保活与动作流水`}
        actions={
          <>
            <Button
              size="sm"
              className="rounded-full"
              disabled={busy !== null}
              onClick={() => void runAction('checkin')}
            >
              {busy === 'checkin' ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <CalendarCheck className="h-3.5 w-3.5" />}
              一键签到领奖
            </Button>
            <Button
              variant="outline"
              size="sm"
              className="rounded-full"
              disabled={busy !== null}
              onClick={() => void runAction('travel')}
            >
              {busy === 'travel' ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Gift className="h-3.5 w-3.5" />}
              领取 Pro 福利
            </Button>
            <Button
              variant="outline"
              size="sm"
              className="rounded-full"
              disabled={busy !== null}
              onClick={() => void runAction('trigger')}
            >
              {busy === 'trigger' ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Play className="h-3.5 w-3.5" />}
              立即巡检
            </Button>
            <Button
              variant="outline"
              size="sm"
              className="rounded-full"
              disabled={busy !== null}
              onClick={() => void runAction('toggle')}
            >
              <Power className="h-3.5 w-3.5" />
              {schedEnabled ? '暂停调度' : '开启调度'}
            </Button>
            <Button variant="ghost" size="icon" className="h-8 w-8 rounded-full" onClick={() => void reload()} aria-label="刷新">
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
      {Object.keys(errors).length > 0 && <LoadError message="部分数据刷新失败" onRetry={reload} />}

      <section className="grid grid-cols-2 gap-3 lg:grid-cols-4 md:gap-4">
        <StatCard
          label="后台定时调度"
          value={schedEnabled ? '运行中' : '已暂停'}
          hint={nextRunStr ? `下次执行：${nextRunStr}（排程 ${checkinScheduleStr}）` : `签到排程：${checkinScheduleStr}`}
          icon={Power}
          tone={schedEnabled ? 'success' : 'warning'}
        />
        <StatCard
          label="近 30 天动作流水"
          value={fmtNumber(stats.total)}
          hint={statsHintParts.join(' · ')}
          icon={History}
          tone="info"
        />
        <StatCard
          label="累计签到获得"
          value={`+${fmtNumber(stats.earnedTotal)}`}
          hint="含手动与自动调度（发入资源包）"
          icon={CalendarCheck}
          tone="warning"
        />
        <StatCard
          label="下次刷新窗口"
          value={nextWindowShort}
          hint={`每日 10:00 (UTC+8) 换轮 · ${realmName} ${fmtNumber(taskAccounts.length)} 个账号`}
          icon={Clock}
          tone="accent"
        />
      </section>

      <section className="overflow-hidden rounded-[20px] bg-muted">
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border/60 px-4 py-3">
          <div className="flex items-center gap-2 text-sm font-medium">
            <Sparkles className="h-4 w-4" />
            当前官方活动状态（实时）
          </div>
          <span className="text-[11px] text-muted-foreground">
            {cycle?.cycle_date ? `本轮周期 ${cycle.cycle_date} · ` : ''}
            {nextWindowNote ? `下次刷新 ${nextWindowNote}` : '每日 10:00（UTC+8）刷新'}
          </span>
        </div>
        <div className="p-4">
          {viewTasks.length === 0 ? (
            <div className="text-xs leading-5 text-muted-foreground">
              {viewMsg || `当前 ${realmName} 暂无上游返回的官方活动`}
            </div>
          ) : (
            <div className="grid grid-cols-1 gap-2.5 md:grid-cols-2">
              {viewTasks.map((task, idx) => {
                const badge = campaignStatusBadge(task.status);
                const rewardBadge = task.reward_credit && task.reward_credit > 0
                  ? `+${fmtNumber(task.reward_credit)} Credits`
                  : (task.reward_text || '');
                return (
                  <div
                    key={task.task_code || idx}
                    className="flex flex-col gap-1.5 rounded-2xl border border-border/50 bg-background/50 px-3.5 py-2.5"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="flex min-w-0 items-center gap-2">
                        <span className="truncate text-xs font-medium text-foreground">
                          {task.name || task.task_code || '官方活动'}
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
                        {task.description}
                      </p>
                    )}
                  </div>
                );
              })}
            </div>
          )}
          {claimedCodes.length > 0 && (
            <div className="mt-3 flex flex-wrap items-center gap-2 border-t border-border/50 pt-2.5 text-[11px] text-muted-foreground">
              <span>已领兑换码：</span>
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
              签到与领取流水
            </div>
            <span className="text-[11px] text-muted-foreground">最近 {activity.length} 条</span>
          </div>
          <div className="max-h-[460px] overflow-auto">
            {activity.length === 0 ? (
              <div className="py-12 text-center text-xs text-muted-foreground">暂无签到或领取记录</div>
            ) : (
              <Table>
                <TableHeader>
                  <TableRow className="border-b border-border/60 hover:bg-transparent">
                    <TableHead className="pl-4 text-[11px] text-muted-foreground">时间</TableHead>
                    <TableHead className="text-[11px] text-muted-foreground">账号</TableHead>
                    <TableHead className="text-[11px] text-muted-foreground">动作</TableHead>
                    <TableHead className="text-[11px] text-muted-foreground">结果</TableHead>
                    <TableHead className="pr-4 text-[11px] text-muted-foreground">详情</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {activity.map((row, idx) => (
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
                            {row.kind || 'checkin'}
                          </Badge>
                          {row.source === 'scheduler' && (
                            <Badge variant="outline" className="rounded-full px-1.5 text-[10px] text-muted-foreground">
                              自动
                            </Badge>
                          )}
                        </div>
                      </TableCell>
                      <TableCell className="text-xs">
                        {!row.ok ? (
                          <span className="text-red-500">失败</span>
                        ) : (Number(row.amount || 0) > 0) ? (
                          <span className="text-emerald-600 dark:text-emerald-400">
                            +{row.amount}
                          </span>
                        ) : (row.outcome === 'already_claimed' || row.outcome === 'already' || row.outcome === 'blocked') ? (
                          <span className="text-muted-foreground">本轮已领</span>
                        ) : (row.outcome === 'no_credit' || row.outcome === 'not_available') ? (
                          <span className="text-amber-600 dark:text-amber-400">
                            {row.outcome === 'not_available' ? '不可领' : '无新增'}
                          </span>
                        ) : (
                          <span className="text-emerald-600 dark:text-emerald-400">成功</span>
                        )}
                      </TableCell>
                      <TableCell className="max-w-[260px] truncate pr-4 text-xs text-muted-foreground" title={row.detail}>
                        {row.detail || row.outcome || '—'}
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            )}
          </div>
        </div>

        <div className="flex flex-col overflow-hidden rounded-[20px] bg-muted lg:col-span-2">
          <div className="flex items-center justify-between gap-2 border-b border-border/60 px-4 py-3">
            <div className="flex items-center gap-2 text-sm font-medium">
              <ScrollText className="h-4 w-4" />
              {effectiveLogTab === 'scheduler' ? '定时调度日志' : '网关实时运行日志'}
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
                调度 ({schedulerLogs.length})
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
                网关 ({runtimeLines.length})
              </button>
            </div>
          </div>
          <pre className="scroll-slim max-h-[460px] flex-1 overflow-auto p-3 font-mono text-[11px] leading-5 text-muted-foreground">
            {activeLogs.length ? activeLogs.join('\n') : '暂无运行日志'}
          </pre>
        </div>
      </section>
    </div>
  );
}
