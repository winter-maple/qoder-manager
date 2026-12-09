'use client';

import {useRef, useState, type KeyboardEvent} from 'react';
import {
  ChevronLeft,
  ChevronRight,
  Columns3,
  Filter,
} from 'lucide-react';
import {motion} from 'motion/react';
import {Button} from '@/components/ui/button';
import {Popover, PopoverContent, PopoverTrigger} from '@/components/ui/popover';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import {SkeletonBar} from '@/components/common/states/SkeletonBar';
import {MetricToggletip} from './MetricToggletip';
import {fmtCredit, fmtNumber} from '@/lib/format';
import {useT} from '@/lib/i18n/provider';
import {
  channelMeta,
  fmtCcsTokens,
  fmtDisplayUsd,
  fmtHitRate,
  fmtLogDuration,
  fmtLogSpeed,
  fmtLogTime,
  logRowHitRate,
  logRowNewInput,
} from '@/lib/stats-overview';
import type {RequestLog, StatsOverviewBreakdownRow} from '@/lib/types';
import {cn} from '@/lib/utils';

export type StatsDataTabKey = 'logs' | 'models' | 'accounts' | 'keys';

const TAB_ORDER: StatsDataTabKey[] = ['logs', 'models', 'accounts', 'keys'];
const DATA_TAB_SPRING = {type: 'spring' as const, bounce: 0, duration: 0.28};

type LogColKey =
  | 'channel'
  | 'account'
  | 'cost'
  | 'new_input'
  | 'output'
  | 'cache_hit'
  | 'hit_rate'
  | 'speed'
  | 'ttft'
  | 'latency'
  | 'status';

type BreakdownColKey =
  | 'credit'
  | 'new_input'
  | 'output'
  | 'cache_hit'
  | 'hit_rate'
  | 'speed'
  | 'ttft'
  | 'latency';

const DEFAULT_LOG_COLS: Record<LogColKey, boolean> = {
  channel: true,
  account: true,
  cost: true,
  new_input: true,
  output: true,
  cache_hit: true,
  hit_rate: true,
  speed: true,
  ttft: true,
  latency: true,
  status: true,
};

const DEFAULT_BREAKDOWN_COLS: Record<BreakdownColKey, boolean> = {
  credit: true,
  new_input: true,
  output: true,
  cache_hit: true,
  hit_rate: true,
  speed: true,
  ttft: true,
  latency: true,
};

export interface StatsDataTabsProps {
  activeTab: StatsDataTabKey;
  onTabChange: (tab: StatsDataTabKey) => void;
  singleDay: boolean;
  // Request logs state
  logs: RequestLog[];
  logsTotal: number;
  logsPage: number;
  logsPageSize: number;
  logsLoading: boolean;
  statusFilter: string;
  onStatusFilterChange: (v: string) => void;
  onLogsPageChange: (page: number) => void;
  onSelectLog: (log: RequestLog) => void;
  // Breakdowns
  byModel: StatsOverviewBreakdownRow[];
  byAccount: StatsOverviewBreakdownRow[];
  byKey: StatsOverviewBreakdownRow[];
  overviewLoading?: boolean;
  // Active entity filters for quick row-click drilldown
  activeModel: string;
  activeAccount: string;
  activeKeyId: string;
  onToggleModel: (model: string) => void;
  onToggleAccount: (account: string) => void;
  onToggleKey: (keyId: string) => void;
}

const ALL_STATUS = '__all__';

function statusBadgeClass(status: number): string {
  if (status >= 200 && status < 300) return 'text-foreground/90';
  if (status >= 400 && status < 500) return 'text-amber-600 dark:text-amber-400 font-medium';
  return 'text-red-600 dark:text-red-400 font-medium';
}

export function StatsDataTabs({
  activeTab,
  onTabChange,
  singleDay,
  logs,
  logsTotal,
  logsPage,
  logsPageSize,
  logsLoading,
  statusFilter,
  onStatusFilterChange,
  onLogsPageChange,
  onSelectLog,
  byModel,
  byAccount,
  byKey,
  overviewLoading,
  activeModel,
  activeAccount,
  activeKeyId,
  onToggleModel,
  onToggleAccount,
  onToggleKey,
}: StatsDataTabsProps) {
  const t = useT();
  const tabRefs = useRef<Array<HTMLButtonElement | null>>([]);
  const [logCols, setLogCols] = useState<Record<LogColKey, boolean>>(DEFAULT_LOG_COLS);
  const [bdCols, setBdCols] = useState<Record<BreakdownColKey, boolean>>(DEFAULT_BREAKDOWN_COLS);

  const totalPages = Math.max(1, Math.ceil(logsTotal / logsPageSize));

  const focusTab = (idx: number) => {
    const next = (idx + TAB_ORDER.length) % TAB_ORDER.length;
    onTabChange(TAB_ORDER[next]);
    tabRefs.current[next]?.focus();
  };

  const handleTabKeyDown = (e: KeyboardEvent<HTMLButtonElement>, idx: number) => {
    if (e.key === 'ArrowRight') {
      e.preventDefault();
      focusTab(idx + 1);
    } else if (e.key === 'ArrowLeft') {
      e.preventDefault();
      focusTab(idx - 1);
    } else if (e.key === 'Home') {
      e.preventDefault();
      focusTab(0);
    } else if (e.key === 'End') {
      e.preventDefault();
      focusTab(TAB_ORDER.length - 1);
    }
  };

  const tabs: Array<{key: StatsDataTabKey; label: string; count: number}> = [
    {key: 'logs', label: t('stats.ccsTabLogs'), count: logsTotal},
    {key: 'models', label: t('stats.ccsTabModels'), count: byModel.length},
    {key: 'accounts', label: t('stats.ccsTabAccounts'), count: byAccount.length},
    {key: 'keys', label: t('stats.ccsTabKeys'), count: byKey.length},
  ];

  const logColItems: Array<{key: LogColKey; label: string}> = [
    {key: 'channel', label: t('stats.ccsColChannel')},
    {key: 'account', label: t('stats.ccsColAccount')},
    {key: 'cost', label: t('stats.ccsColCost')},
    {key: 'new_input', label: t('stats.ccsNewInput')},
    {key: 'output', label: t('stats.ccsOutput')},
    {key: 'cache_hit', label: t('stats.ccsCacheHit')},
    {key: 'hit_rate', label: t('stats.ccsColHitRate')},
    {key: 'speed', label: t('stats.ccsColSpeed')},
    {key: 'ttft', label: t('stats.ccsColTtft')},
    {key: 'latency', label: t('stats.ccsColLatency')},
    {key: 'status', label: t('stats.ccsColStatus')},
  ];

  const bdColItems: Array<{key: BreakdownColKey; label: string}> = [
    {key: 'credit', label: t('stats.ccsActualCredit')},
    {key: 'new_input', label: t('stats.ccsNewInput')},
    {key: 'output', label: t('stats.ccsOutput')},
    {key: 'cache_hit', label: t('stats.ccsCacheHit')},
    {key: 'hit_rate', label: t('stats.ccsColHitRate')},
    {key: 'speed', label: t('stats.ccsColAvgSpeed')},
    {key: 'ttft', label: t('stats.ccsColAvgTtft')},
    {key: 'latency', label: t('stats.ccsColAvgLatency')},
  ];

  const breakdownRows =
    activeTab === 'models' ? byModel : activeTab === 'accounts' ? byAccount : byKey;

  const activeEntityValue =
    activeTab === 'models' ? activeModel : activeTab === 'accounts' ? activeAccount : activeKeyId;

  const handleBreakdownClick = (row: StatsOverviewBreakdownRow) => {
    if (activeTab === 'models') onToggleModel(activeModel === row.key ? '' : row.key);
    else if (activeTab === 'accounts') onToggleAccount(activeAccount === row.key ? '' : row.key);
    else if (activeTab === 'keys') onToggleKey(activeKeyId === row.key ? '' : row.key);
  };

  return (
    <section className="overflow-hidden rounded-[20px] border border-border/70 bg-card shadow-xs">
      {/* Header strip: single-row non-wrapping tablist + status filter + column picker */}
      <div className="flex items-center justify-between gap-3 border-b border-border/60 px-4">
        <div
          role="tablist"
          aria-label={t('stats.ccsDataTabsAria')}
          className="flex flex-nowrap items-center gap-1 overflow-x-auto hide-scrollbar"
        >
          {tabs.map((tab, idx) => {
            const active = activeTab === tab.key;
            return (
              <button
                key={tab.key}
                ref={(el) => {
                  tabRefs.current[idx] = el;
                }}
                type="button"
                role="tab"
                id={`stats-data-tab-${tab.key}`}
                aria-selected={active}
                aria-controls={`stats-data-panel-${tab.key}`}
                tabIndex={active ? 0 : -1}
                onClick={() => onTabChange(tab.key)}
                onKeyDown={(e) => handleTabKeyDown(e, idx)}
                className={cn(
                  'relative inline-flex shrink-0 cursor-pointer items-center gap-1.5 px-3 py-3 text-xs font-medium whitespace-nowrap transition-colors focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-ring',
                  active ? 'text-foreground' : 'text-muted-foreground hover:text-foreground',
                )}
              >
                <span>{tab.label}</span>
                <span className="rounded-md bg-muted/80 px-1.5 py-0.5 text-[11px] text-muted-foreground tabular-nums">
                  {fmtNumber(tab.count)}
                </span>
                {active && (
                  <motion.span
                    layoutId="stats-data-underline"
                    transition={DATA_TAB_SPRING}
                    aria-hidden="true"
                    className="pointer-events-none absolute inset-x-2 bottom-0 border-b-2 border-foreground"
                  />
                )}
              </button>
            );
          })}
        </div>

        <div className="flex shrink-0 items-center gap-1.5 py-2">
          {activeTab === 'logs' && (
            <Select
              value={statusFilter || ALL_STATUS}
              onValueChange={(v) => onStatusFilterChange(v === ALL_STATUS ? '' : v)}
            >
              <SelectTrigger
                className="h-7 w-auto min-w-[92px] gap-1.5 rounded-md border-border/60 bg-background/60 px-2 text-xs"
                aria-label={t('stats.ccsColStatus')}
              >
                <Filter className="h-3 w-3 text-muted-foreground" aria-hidden="true" />
                <SelectValue />
              </SelectTrigger>
              <SelectContent align="end">
                <SelectItem value={ALL_STATUS}>{t('stats.ccsStatusAll')}</SelectItem>
                <SelectItem value="200">200</SelectItem>
                <SelectItem value="2xx">2xx</SelectItem>
                <SelectItem value="4xx">4xx</SelectItem>
                <SelectItem value="5xx">5xx</SelectItem>
                <SelectItem value="error">{t('stats.ccsStatusError')}</SelectItem>
              </SelectContent>
            </Select>
          )}

          <Popover>
            <PopoverTrigger asChild>
              <Button
                type="button"
                variant="ghost"
                size="icon"
                className="h-7 w-7 rounded-md text-muted-foreground hover:text-foreground"
                aria-label={t('stats.ccsToggleColumns')}
              >
                <Columns3 className="h-3.5 w-3.5" aria-hidden="true" />
              </Button>
            </PopoverTrigger>
            <PopoverContent align="end" className="w-48 rounded-xl p-2.5">
              <div className="mb-2 px-1 text-[11px] font-semibold text-muted-foreground">
                {t('stats.ccsToggleColumns')}
              </div>
              <div className="space-y-1">
                {activeTab === 'logs'
                  ? logColItems.map((col) => (
                      <label
                        key={col.key}
                        className="flex cursor-pointer items-center gap-2 rounded-md px-1.5 py-1 text-xs hover:bg-muted/60"
                      >
                        <input
                          type="checkbox"
                          checked={logCols[col.key]}
                          onChange={(e) =>
                            setLogCols((prev) => ({...prev, [col.key]: e.target.checked}))
                          }
                          className="h-3.5 w-3.5 accent-foreground"
                        />
                        <span>{col.label}</span>
                      </label>
                    ))
                  : bdColItems.map((col) => (
                      <label
                        key={col.key}
                        className="flex cursor-pointer items-center gap-2 rounded-md px-1.5 py-1 text-xs hover:bg-muted/60"
                      >
                        <input
                          type="checkbox"
                          checked={bdCols[col.key]}
                          onChange={(e) =>
                            setBdCols((prev) => ({...prev, [col.key]: e.target.checked}))
                          }
                          className="h-3.5 w-3.5 accent-foreground"
                        />
                        <span>{col.label}</span>
                      </label>
                    ))}
              </div>
            </PopoverContent>
          </Popover>
        </div>
      </div>

      {/* Tabpanel content */}
      {activeTab === 'logs' ? (
        <div
          id="stats-data-panel-logs"
          role="tabpanel"
          aria-labelledby="stats-data-tab-logs"
        >
          <div
            role="region"
            tabIndex={0}
            aria-label={t('stats.ccsLogsTableAria')}
            className="max-h-[540px] overflow-x-auto overflow-y-auto scroll-slim focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-ring"
          >
            <table className="w-full min-w-[920px] border-separate border-spacing-0 text-xs">
              <thead className="sticky top-0 z-10 bg-card/95 backdrop-blur-sm">
                <tr className="text-[11px] font-medium text-muted-foreground">
                  <th scope="col" className="border-b border-border/60 px-4 py-2.5 text-left whitespace-nowrap">
                    {t('stats.ccsColTime')}
                  </th>
                  {logCols.channel && (
                    <th scope="col" className="border-b border-border/60 px-3 py-2.5 text-left whitespace-nowrap">
                      {t('stats.ccsColChannel')}
                    </th>
                  )}
                  {logCols.account && (
                    <th scope="col" className="border-b border-border/60 px-3 py-2.5 text-left whitespace-nowrap">
                      {t('stats.ccsColAccount')}
                    </th>
                  )}
                  <th scope="col" className="border-b border-border/60 px-3 py-2.5 text-left whitespace-nowrap">
                    {t('stats.ccsColModel')}
                  </th>
                  {logCols.cost && (
                    <th scope="col" className="border-b border-border/60 px-3 py-2.5 text-right whitespace-nowrap">
                      {t('stats.ccsColCost')}
                    </th>
                  )}
                  {logCols.new_input && (
                    <th scope="col" className="border-b border-border/60 px-3 py-2.5 text-right whitespace-nowrap">
                      {t('stats.ccsNewInput')}
                    </th>
                  )}
                  {logCols.output && (
                    <th scope="col" className="border-b border-border/60 px-3 py-2.5 text-right whitespace-nowrap">
                      {t('stats.ccsOutput')}
                    </th>
                  )}
                  {logCols.cache_hit && (
                    <th scope="col" className="border-b border-border/60 px-3 py-2.5 text-right whitespace-nowrap">
                      {t('stats.ccsCacheHit')}
                    </th>
                  )}
                  {logCols.hit_rate && (
                    <th scope="col" className="border-b border-border/60 px-3 py-2.5 text-right whitespace-nowrap">
                      <span className="inline-flex items-center justify-end gap-1">
                        <span>{t('stats.ccsColHitRate')}</span>
                        <MetricToggletip
                          label={t('stats.ccsHitRateHelpAria')}
                          content={t('stats.ccsCacheHitHelp')}
                        />
                      </span>
                    </th>
                  )}
                  {logCols.speed && (
                    <th scope="col" className="border-b border-border/60 px-3 py-2.5 text-right whitespace-nowrap">
                      <span className="inline-flex items-center justify-end gap-1">
                        <span>{t('stats.ccsColSpeed')}</span>
                        <MetricToggletip
                          label={t('stats.ccsSpeedHelpAria')}
                          content={t('stats.ccsSpeedHelp')}
                        />
                      </span>
                    </th>
                  )}
                  {logCols.ttft && (
                    <th scope="col" className="border-b border-border/60 px-3 py-2.5 text-right whitespace-nowrap">
                      <span className="inline-flex items-center justify-end gap-1">
                        <span>{t('stats.ccsColTtft')}</span>
                        <MetricToggletip
                          label={t('stats.ccsTtftHelpAria')}
                          content={t('stats.ccsTtftHelp')}
                        />
                      </span>
                    </th>
                  )}
                  {logCols.latency && (
                    <th scope="col" className="border-b border-border/60 px-3 py-2.5 text-right whitespace-nowrap">
                      {t('stats.ccsColLatency')}
                    </th>
                  )}
                  {logCols.status && (
                    <th scope="col" className="border-b border-border/60 px-4 py-2.5 text-right whitespace-nowrap">
                      {t('stats.ccsColStatus')}
                    </th>
                  )}
                </tr>
              </thead>
              <tbody className="tabular-nums">
                {logsLoading && logs.length === 0 ? (
                  <tr>
                    <td colSpan={13} className="p-4">
                      <SkeletonBar className="h-28 w-full rounded-xl" />
                    </td>
                  </tr>
                ) : logs.length === 0 ? (
                  <tr>
                    <td colSpan={13} className="px-4 py-12 text-center text-xs text-muted-foreground">
                      {t('stats.ccsNoLogs')}
                    </td>
                  </tr>
                ) : (
                  logs.map((row) => {
                    const ch = channelMeta(row.channel);
                    const newIn = logRowNewInput(row);
                    const hitRate = logRowHitRate(row);
                    return (
                      <tr
                        key={row.id}
                        onClick={() => onSelectLog(row)}
                        className="cursor-pointer transition-colors hover:bg-muted/35"
                      >
                        <td className="border-b border-border/40 px-4 py-2.5 font-mono text-[11px] text-muted-foreground whitespace-nowrap">
                          {fmtLogTime(row.ts, singleDay)}
                        </td>
                        {logCols.channel && (
                          <td className="border-b border-border/40 px-3 py-2.5 whitespace-nowrap">
                            <span className="inline-flex items-center gap-1.5">
                              <span
                                className="inline-flex h-4 w-4 shrink-0 items-center justify-center rounded text-[9px] font-bold text-white"
                                style={{backgroundColor: ch.color}}
                                aria-hidden="true"
                              >
                                {ch.short}
                              </span>
                              <span className="text-foreground/90">{ch.label}</span>
                            </span>
                          </td>
                        )}
                        {logCols.account && (
                          <td className="max-w-[140px] truncate border-b border-border/40 px-3 py-2.5 text-muted-foreground">
                            {row.account || '—'}
                          </td>
                        )}
                        <td className="max-w-[220px] truncate border-b border-border/40 px-3 py-2.5 font-mono text-[11px] text-foreground">
                          <span>{row.model || '—'}</span>
                          {row.mapped_model && (
                            <span className="ml-1 text-[10px] text-muted-foreground">
                              → {row.mapped_model}
                            </span>
                          )}
                        </td>
                        {logCols.cost && (
                          <td className="border-b border-border/40 px-3 py-2.5 text-right font-semibold text-foreground whitespace-nowrap">
                            {fmtDisplayUsd(row.cost)}
                          </td>
                        )}
                        {logCols.new_input && (
                          <td className="border-b border-border/40 px-3 py-2.5 text-right text-foreground/90 whitespace-nowrap">
                            {fmtCcsTokens(newIn)}
                          </td>
                        )}
                        {logCols.output && (
                          <td className="border-b border-border/40 px-3 py-2.5 text-right text-foreground/90 whitespace-nowrap">
                            {fmtCcsTokens(row.completion_tokens)}
                          </td>
                        )}
                        {logCols.cache_hit && (
                          <td className="border-b border-border/40 px-3 py-2.5 text-right text-muted-foreground whitespace-nowrap">
                            {row.cache_hit_tokens != null ? fmtCcsTokens(row.cache_hit_tokens) : '—'}
                          </td>
                        )}
                        {logCols.hit_rate && (
                          <td className="border-b border-border/40 px-3 py-2.5 text-right text-foreground/90 whitespace-nowrap">
                            {fmtHitRate(hitRate)}
                          </td>
                        )}
                        {logCols.speed && (
                          <td className="border-b border-border/40 px-3 py-2.5 text-right text-muted-foreground whitespace-nowrap">
                            {fmtLogSpeed(row.tokens_per_sec)}
                          </td>
                        )}
                        {logCols.ttft && (
                          <td className="border-b border-border/40 px-3 py-2.5 text-right text-muted-foreground whitespace-nowrap">
                            {fmtLogDuration(row.first_token_ms)}
                          </td>
                        )}
                        {logCols.latency && (
                          <td className="border-b border-border/40 px-3 py-2.5 text-right text-foreground/90 whitespace-nowrap">
                            {fmtLogDuration(row.latency_ms)}
                          </td>
                        )}
                        {logCols.status && (
                          <td className={cn('border-b border-border/40 px-4 py-2.5 text-right font-mono whitespace-nowrap', statusBadgeClass(row.status))}>
                            {row.status}
                          </td>
                        )}
                      </tr>
                    );
                  })
                )}
              </tbody>
            </table>
          </div>

          {/* Compact pagination footer */}
          {logsTotal > logsPageSize && (
            <div className="flex items-center justify-between border-t border-border/60 px-4 py-2.5 text-xs text-muted-foreground">
              <span className="tabular-nums">
                {t('stats.ccsPaginationInfo', {
                  total: fmtNumber(logsTotal),
                  page: String(logsPage),
                  pages: String(totalPages),
                })}
              </span>
              <div className="flex items-center gap-1.5">
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  className="h-7 px-2 text-xs"
                  disabled={logsPage <= 1 || logsLoading}
                  onClick={() => onLogsPageChange(logsPage - 1)}
                >
                  <ChevronLeft className="h-3.5 w-3.5" aria-hidden="true" />
                  <span>{t('common.previousPage')}</span>
                </Button>
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  className="h-7 px-2 text-xs"
                  disabled={logsPage >= totalPages || logsLoading}
                  onClick={() => onLogsPageChange(logsPage + 1)}
                >
                  <span>{t('common.nextPage')}</span>
                  <ChevronRight className="h-3.5 w-3.5" aria-hidden="true" />
                </Button>
              </div>
            </div>
          )}
        </div>
      ) : (
        <div
          id={`stats-data-panel-${activeTab}`}
          role="tabpanel"
          aria-labelledby={`stats-data-tab-${activeTab}`}
        >
          <div
            role="region"
            tabIndex={0}
            aria-label={t('stats.ccsBreakdownTableAria')}
            className="max-h-[540px] overflow-x-auto overflow-y-auto scroll-slim focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-ring"
          >
            <table className="w-full min-w-[820px] border-separate border-spacing-0 text-xs">
              <thead className="sticky top-0 z-10 bg-card/95 backdrop-blur-sm">
                <tr className="text-[11px] font-medium text-muted-foreground">
                  <th scope="col" className="border-b border-border/60 px-4 py-2.5 text-left whitespace-nowrap">
                    {activeTab === 'models'
                      ? t('stats.ccsColModel')
                      : activeTab === 'accounts'
                        ? t('stats.ccsColAccount')
                        : t('stats.ccsColKey')}
                  </th>
                  <th scope="col" className="border-b border-border/60 px-3 py-2.5 text-right whitespace-nowrap">
                    {t('metric.requests')}
                  </th>
                  <th scope="col" className="border-b border-border/60 px-3 py-2.5 text-right whitespace-nowrap">
                    {t('stats.ccsColCost')}
                  </th>
                  {bdCols.credit && (
                    <th scope="col" className="border-b border-border/60 px-3 py-2.5 text-right whitespace-nowrap">
                      {t('stats.ccsActualCredit')}
                    </th>
                  )}
                  {bdCols.new_input && (
                    <th scope="col" className="border-b border-border/60 px-3 py-2.5 text-right whitespace-nowrap">
                      {t('stats.ccsNewInput')}
                    </th>
                  )}
                  {bdCols.output && (
                    <th scope="col" className="border-b border-border/60 px-3 py-2.5 text-right whitespace-nowrap">
                      {t('stats.ccsOutput')}
                    </th>
                  )}
                  {bdCols.cache_hit && (
                    <th scope="col" className="border-b border-border/60 px-3 py-2.5 text-right whitespace-nowrap">
                      {t('stats.ccsCacheHit')}
                    </th>
                  )}
                  {bdCols.hit_rate && (
                    <th scope="col" className="border-b border-border/60 px-3 py-2.5 text-right whitespace-nowrap">
                      {t('stats.ccsColHitRate')}
                    </th>
                  )}
                  {bdCols.speed && (
                    <th scope="col" className="border-b border-border/60 px-3 py-2.5 text-right whitespace-nowrap">
                      {t('stats.ccsColAvgSpeed')}
                    </th>
                  )}
                  {bdCols.ttft && (
                    <th scope="col" className="border-b border-border/60 px-3 py-2.5 text-right whitespace-nowrap">
                      {t('stats.ccsColAvgTtft')}
                    </th>
                  )}
                  {bdCols.latency && (
                    <th scope="col" className="border-b border-border/60 px-4 py-2.5 text-right whitespace-nowrap">
                      {t('stats.ccsColAvgLatency')}
                    </th>
                  )}
                </tr>
              </thead>
              <tbody className="tabular-nums">
                {overviewLoading && breakdownRows.length === 0 ? (
                  <tr>
                    <td colSpan={11} className="p-4">
                      <SkeletonBar className="h-28 w-full rounded-xl" />
                    </td>
                  </tr>
                ) : breakdownRows.length === 0 ? (
                  <tr>
                    <td colSpan={11} className="px-4 py-12 text-center text-xs text-muted-foreground">
                      {t('stats.emptyTitle')}
                    </td>
                  </tr>
                ) : (
                  breakdownRows.map((row) => {
                    const selected = Boolean(activeEntityValue && activeEntityValue === row.key);
                    return (
                      <tr
                        key={row.key}
                        onClick={() => handleBreakdownClick(row)}
                        title={t('stats.ccsRowFilterHint')}
                        className={cn(
                          'cursor-pointer transition-colors hover:bg-muted/35',
                          selected && 'bg-muted/50',
                        )}
                      >
                        <td className="max-w-[240px] truncate border-b border-border/40 px-4 py-2.5 text-foreground">
                          <span className={cn(activeTab === 'models' && 'font-mono text-[11px]', 'font-medium')}>
                            {row.name}
                          </span>
                          {row.sublabel && (
                            <span className="ml-1.5 font-mono text-[10px] text-muted-foreground">
                              ({row.sublabel})
                            </span>
                          )}
                          {selected && (
                            <span className="ml-2 rounded-full bg-foreground/15 px-1.5 py-0.5 text-[10px] font-medium text-foreground">
                              {t('stats.ccsFilteredBadge')}
                            </span>
                          )}
                        </td>
                        <td className="border-b border-border/40 px-3 py-2.5 text-right text-foreground/90 whitespace-nowrap">
                          {fmtNumber(row.requests)}
                          {row.failed > 0 && (
                            <span className="ml-1 text-[10px] text-amber-500">
                              +{fmtNumber(row.failed)}
                            </span>
                          )}
                        </td>
                        <td className="border-b border-border/40 px-3 py-2.5 text-right font-semibold text-foreground whitespace-nowrap">
                          {fmtDisplayUsd(row.cost)}
                        </td>
                        {bdCols.credit && (
                          <td className="border-b border-border/40 px-3 py-2.5 text-right text-foreground/90 whitespace-nowrap">
                            {fmtCredit(row.credit)}
                          </td>
                        )}
                        {bdCols.new_input && (
                          <td className="border-b border-border/40 px-3 py-2.5 text-right text-foreground/90 whitespace-nowrap">
                            {fmtCcsTokens(row.new_input_tokens)}
                          </td>
                        )}
                        {bdCols.output && (
                          <td className="border-b border-border/40 px-3 py-2.5 text-right text-foreground/90 whitespace-nowrap">
                            {fmtCcsTokens(row.completion_tokens)}
                          </td>
                        )}
                        {bdCols.cache_hit && (
                          <td className="border-b border-border/40 px-3 py-2.5 text-right text-muted-foreground whitespace-nowrap">
                            {fmtCcsTokens(row.cache_hit_tokens)}
                          </td>
                        )}
                        {bdCols.hit_rate && (
                          <td className="border-b border-border/40 px-3 py-2.5 text-right text-foreground/90 whitespace-nowrap">
                            {fmtHitRate(row.cache_hit_rate)}
                          </td>
                        )}
                        {bdCols.speed && (
                          <td className="border-b border-border/40 px-3 py-2.5 text-right text-muted-foreground whitespace-nowrap">
                            {fmtLogSpeed(row.tokens_per_sec)}
                          </td>
                        )}
                        {bdCols.ttft && (
                          <td className="border-b border-border/40 px-3 py-2.5 text-right text-muted-foreground whitespace-nowrap">
                            {fmtLogDuration(row.avg_ttft_ms)}
                          </td>
                        )}
                        {bdCols.latency && (
                          <td className="border-b border-border/40 px-4 py-2.5 text-right text-foreground/90 whitespace-nowrap">
                            {fmtLogDuration(row.avg_latency_ms)}
                          </td>
                        )}
                      </tr>
                    );
                  })
                )}
              </tbody>
            </table>
          </div>
        </div>
      )}
    </section>
  );
}
