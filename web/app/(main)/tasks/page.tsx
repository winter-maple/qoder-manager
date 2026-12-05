'use client';

import {useState} from 'react';
import {
  CalendarCheck,
  Gift,
  History,
  Loader2,
  Play,
  Power,
  RefreshCw,
  ScrollText,
} from 'lucide-react';
import {useAsyncAll} from '@/lib/use-async-data';
import {useHeartbeat} from '@/lib/use-heartbeat';
import {useRealm} from '@/lib/realm-context';
import {accountApi, qoderApi, errText} from '@/lib/api';
import {classifyCheckinAllResult} from '@/lib/checkin-feedback';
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
  ok?: boolean;
  uid?: string;
  nickname?: string;
  realm?: string;
  amount?: number;
  outcome?: string;
  detail?: string;
}

export default function TasksPage() {
  const {realm, label: realmName} = useRealm();
  const [busy, setBusy] = useState<string | null>(null);

  const {values, errors, isInitialLoading, isInitialFailed, isRefreshing, reload} = useAsyncAll({
    qoder: () => qoderApi.tasksView(realm),
    runtimeLogs: () => accountApi.upstreamLogs(120),
  }, [realm]);

  useHeartbeat(reload, 60000);

  const scheduler = (values.qoder?.scheduler ?? {}) as Record<string, unknown>;
  const view = (values.qoder?.view ?? {}) as Record<string, unknown>;
  const activity = ((values.qoder?.activity ?? []) as ActivityRow[]);
  const runtimeLines = values.runtimeLogs?.lines ?? [];
  const schedEnabled = Boolean(scheduler.enabled);

  const okCount = activity.filter((a) => a.ok).length;
  const earnedTotal = activity.reduce((sum, a) => sum + (Number(a.amount) || 0), 0);
  const taskAccounts = Array.isArray(view.accounts) ? (view.accounts as Record<string, unknown>[]) : [];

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
          hint={(scheduler.next_run_time || scheduler.next_run) ? `下次执行：${String(scheduler.next_run_time || scheduler.next_run)}` : '整点自动签到与保活'}
          icon={Power}
          tone={schedEnabled ? 'success' : 'warning'}
        />
        <StatCard
          label="近 30 天动作流水"
          value={fmtNumber(activity.length)}
          hint={`成功 ${fmtNumber(okCount)} · 失败 ${fmtNumber(activity.length - okCount)}`}
          icon={History}
          tone="info"
        />
        <StatCard
          label="累计签到获得"
          value={`+${fmtNumber(earnedTotal)}`}
          hint="按本机动作流水统计"
          icon={CalendarCheck}
          tone="warning"
        />
        <StatCard
          label="当前区域账号"
          value={fmtNumber(taskAccounts.length)}
          hint={realmName}
          icon={Gift}
          tone="accent"
        />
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
                        <Badge variant="secondary" className="rounded-full text-[10px]">
                          {row.kind || 'checkin'}
                        </Badge>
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
          <div className="flex items-center justify-between border-b border-border/60 px-4 py-3">
            <div className="flex items-center gap-2 text-sm font-medium">
              <ScrollText className="h-4 w-4" />
              网关实时运行日志
            </div>
            <span className="text-[11px] text-muted-foreground">{runtimeLines.length} 行</span>
          </div>
          <pre className="scroll-slim max-h-[460px] flex-1 overflow-auto p-3 font-mono text-[11px] leading-5 text-muted-foreground">
            {runtimeLines.length ? runtimeLines.join('\n') : '暂无运行日志'}
          </pre>
        </div>
      </section>
    </div>
  );
}
