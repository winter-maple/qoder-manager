'use client';

import {ChevronLeft, ChevronRight, ScrollText} from 'lucide-react';
import type {RequestLog} from '@/lib/types';
import {fmtCredit, fmtDateTimeMarked, fmtLatency, fmtMoney, fmtNumber} from '@/lib/format';
import {useT} from '@/lib/i18n/provider';
import {EmptyState} from '@/components/common/layout/EmptyState';
import {SkeletonBar} from '@/components/common/states/SkeletonBar';
import {Badge} from '@/components/ui/badge';
import {Button} from '@/components/ui/button';
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table';

/** 本次请求的缓存命中率：hit / (hit + miss) */
function cachePct(l: RequestLog): string {
  const hit = l.cache_hit_tokens ?? 0;
  const miss = l.cache_miss_tokens ?? 0;
  if (hit + miss <= 0) return '100';
  return String(Math.round((hit / (hit + miss)) * 100));
}

/** 账号列：将 `昵称(uid8)` 拆分为昵称与等宽 uid8 */
function AccountCell({account}: {account: string | null}) {
  if (!account) {
    return <span className="text-muted-foreground/50">—</span>;
  }
  const m = account.match(/^(.*?)\(([^()]*)\)$/);
  return (
    <>
      <span>{m ? m[1] : account}</span>
      {m && m[2] && (
        <span className="ml-1 font-mono text-[11px] text-muted-foreground">{m[2]}</span>
      )}
    </>
  );
}

export interface LogsTableProps {
  logs: RequestLog[];
  total: number;
  page: number;
  pages: number;
  onPageChange: (page: number) => void;
  onSelectLog: (log: RequestLog) => void;
}

/** 请求日志 14 列表格、空态与分页条 */
export function LogsTable({
  logs,
  total,
  page,
  pages,
  onPageChange,
  onSelectLog,
}: LogsTableProps) {
  const t = useT();

  return (
    <section className="overflow-hidden rounded-[20px] bg-muted">
      <Table>
        <TableHeader>
          <TableRow className="border-b border-border/60 hover:bg-transparent">
            <TableHead className="pl-4 text-[11px] text-muted-foreground">{t('logs.colTime')}</TableHead>
            <TableHead className="text-[11px] text-muted-foreground">{t('nav.keys')}</TableHead>
            <TableHead className="text-[11px] text-muted-foreground">IP</TableHead>
            <TableHead className="text-[11px] text-muted-foreground">{t('logs.colAccount')}</TableHead>
            <TableHead className="text-[11px] text-muted-foreground">{t('logs.colChannel')}</TableHead>
            <TableHead className="text-[11px] text-muted-foreground">{t('nav.models')}</TableHead>
            <TableHead className="text-[11px] text-muted-foreground">{t('logs.colEffort')}</TableHead>
            <TableHead className="text-[11px] text-muted-foreground">{t('accounts.colStatus')}</TableHead>
            <TableHead className="text-[11px] text-muted-foreground">{t('logs.colFirstFrame')}</TableHead>
            <TableHead className="text-[11px] text-muted-foreground">{t('logs.colFirstToken')}</TableHead>
            <TableHead className="text-[11px] text-muted-foreground">{t('logs.colLatency')}</TableHead>
            <TableHead className="text-[11px] text-muted-foreground">Token</TableHead>
            <TableHead className="whitespace-nowrap text-[11px] text-muted-foreground">
              {t('logs.colCost')}
            </TableHead>
            <TableHead className="pr-4 text-[11px] text-muted-foreground">{t('metric.paid')} / {t('stats.tokensPerSec')}</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {logs.map((l) => (
            <TableRow
              key={l.id}
              className="cursor-pointer border-b border-border/40"
              onClick={() => onSelectLog(l)}
            >
              <TableCell className="pl-4 text-xs text-muted-foreground">{fmtDateTimeMarked(l.ts)}</TableCell>
              <TableCell className="text-xs">{l.key_name || '—'}</TableCell>
              <TableCell className="font-mono text-xs text-muted-foreground">{l.ip}</TableCell>
              <TableCell className="text-xs">
                <AccountCell account={l.account} />
              </TableCell>
              <TableCell
                className="font-mono text-[11px] text-muted-foreground"
                title={l.channel ? `User-Agent: ${l.ua || ''}` : undefined}
              >
                {l.channel || '—'}
              </TableCell>
              <TableCell className="text-xs">
                <div className="flex flex-wrap items-center gap-1">
                  <span>{l.model || '—'}</span>
                  {l.mapped_model && l.mapped_model !== l.model && (
                    <span className="text-[11px] text-muted-foreground">→{l.mapped_model}</span>
                  )}
                  {(l.trace?.account_switches ?? 0) > 0 && (
                    <Badge variant="secondary" className="rounded-full bg-amber-500/15 px-1.5 py-0 font-mono text-[10px] text-amber-500">
                      ⇄{l.trace?.account_switches}
                    </Badge>
                  )}
                  {(l.trace?.tool_call_count ?? 0) > 0 && (
                    <Badge variant="secondary" className="rounded-full bg-sky-500/15 px-1.5 py-0 font-mono text-[10px] text-sky-400">
                      T×{l.trace?.tool_call_count}
                    </Badge>
                  )}
                  {((l.trace?.output_reasoning_chars ?? 0) > 0 || (l.trace?.reasoning_tokens ?? 0) > 0) && (
                    <Badge variant="secondary" className="rounded-full bg-violet-500/15 px-1.5 py-0 text-[10px] text-violet-400">
                      {t('logs.agentThinkingShort')}
                    </Badge>
                  )}
                </div>
              </TableCell>
              <TableCell className="text-xs">
                {l.effort ? (
                  <Badge variant="secondary" className="rounded-full font-mono text-[10px]">
                    {l.effort}
                  </Badge>
                ) : (
                  <span className="text-muted-foreground/50">—</span>
                )}
              </TableCell>
              <TableCell>
                {l.status >= 200 && l.status < 300 ? (
                  <Badge variant="secondary" className="rounded-full text-emerald-600 dark:text-emerald-400">{l.status}</Badge>
                ) : l.status >= 400 && l.status < 500 ? (
                  <Badge variant="secondary" className="rounded-full bg-amber-500/12 text-amber-600 dark:text-amber-400">
                    {l.status || 'ERR'}
                  </Badge>
                ) : (
                  <Badge variant="destructive" className="rounded-full">{l.status || 'ERR'}</Badge>
                )}
              </TableCell>
              <TableCell className="text-xs tabular-nums text-muted-foreground">
                {l.first_frame_ms != null ? (
                  fmtLatency(l.first_frame_ms)
                ) : (
                  <span className="text-muted-foreground/50">—</span>
                )}
              </TableCell>
              <TableCell
                className={
                  'text-xs tabular-nums ' +
                  (l.first_token_ms != null && l.first_token_ms >= 3000
                    ? 'font-medium text-amber-600 dark:text-amber-400'
                    : 'text-muted-foreground')
                }
              >
                {l.first_token_ms != null ? (
                  fmtLatency(l.first_token_ms)
                ) : (
                  <span className="text-muted-foreground/50">—</span>
                )}
              </TableCell>
              <TableCell className="text-xs tabular-nums text-muted-foreground">
                {fmtLatency(l.latency_ms)}
              </TableCell>
              <TableCell className="text-xs tabular-nums">
                {l.prompt_tokens + l.completion_tokens > 0 ? (
                  fmtNumber(l.prompt_tokens + l.completion_tokens)
                ) : (
                  <span className="text-muted-foreground/70">—</span>
                )}
                {l.stream && <span className="ml-1 text-[11px] text-muted-foreground">{t('logs.streamShort')}</span>}
                {typeof l.cache_hit_tokens === 'number' ? (
                  <span
                    className={
                      'ml-1 text-[10px] ' +
                      (l.cache_hit_tokens > 0
                        ? 'text-emerald-600 dark:text-emerald-400'
                        : 'text-amber-600 dark:text-amber-400')
                    }
                    title={t('logs.cacheTitle', {
                      hit: fmtNumber(l.cache_hit_tokens),
                      miss: fmtNumber(l.cache_miss_tokens ?? 0),
                    })}
                  >
                    {l.cache_hit_tokens > 0
                      ? t('logs.cacheShort', {pct: cachePct(l)})
                      : t('logs.cacheMissShort')}
                  </span>
                ) : null}
              </TableCell>
              <TableCell className="whitespace-nowrap text-xs tabular-nums">
                {l.cost != null ? (
                  fmtMoney(l.cost)
                ) : (
                  <span className="text-muted-foreground/50">—</span>
                )}
              </TableCell>
              <TableCell className="pr-4 text-xs tabular-nums">
                {typeof l.credit === 'number' && l.credit > 0 ? (
                  <span className="text-amber-600 dark:text-amber-400">
                    {fmtCredit(l.credit)}
                  </span>
                ) : typeof l.tokens_per_sec === 'number' && l.tokens_per_sec > 0 ? (
                  <span className="text-emerald-600 dark:text-emerald-400">
                    {l.tokens_per_sec.toFixed(1)} t/s
                  </span>
                ) : typeof l.credit === 'number' ? (
                  <span>{fmtCredit(l.credit)}</span>
                ) : (
                  <span className="text-muted-foreground/70" title={t('logs.noCreditTitle')}>—</span>
                )}
              </TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>

      {!logs.length && (
        <EmptyState
          icon={ScrollText}
          title={t('logs.emptyTitle')}
          description={t('logs.emptyDesc')}
          className="flex flex-col items-center justify-center py-16 text-center"
        />
      )}

      <div className="flex items-center justify-between px-4 py-3">
        <div className="text-[11px] text-muted-foreground">
          {t('logs.pageInfo', {total: fmtNumber(total), page, pages})}
        </div>
        <div className="flex gap-1">
          <Button
            variant="outline"
            size="icon"
            className="h-7 w-7 rounded-md"
            aria-label={t('common.previousPage')}
            disabled={page <= 1}
            onClick={() => onPageChange(Math.max(1, page - 1))}
          >
            <ChevronLeft className="h-3.5 w-3.5" />
          </Button>
          <Button
            variant="outline"
            size="icon"
            className="h-7 w-7 rounded-md"
            aria-label={t('common.nextPage')}
            disabled={page >= pages}
            onClick={() => onPageChange(Math.min(pages, page + 1))}
          >
            <ChevronRight className="h-3.5 w-3.5" />
          </Button>
        </div>
      </div>
    </section>
  );
}

/** 首屏骨架：筛选区 + 8 行表格 + 页码条 */
export function LogsSkeleton() {
  const headWidths = ['w-20', 'w-12', 'w-16', 'w-16', 'w-14', 'w-10', 'w-12', 'w-12', 'w-14', 'w-10'];
  const cellWidths = ['w-24', 'w-14', 'w-20', 'w-20', 'w-16', 'w-10', 'w-12', 'w-12', 'w-16', 'w-12'];
  return (
    <>
      <section className="rounded-[20px] bg-muted p-4">
        <div className="grid grid-cols-2 items-end gap-3 md:grid-cols-7">
          {Array.from({length: 6}, (_, i) => (
            <div key={i} className="space-y-1.5">
              <SkeletonBar className="h-2.5 w-12" />
              <SkeletonBar className="h-9 w-full rounded-md" />
            </div>
          ))}
          <SkeletonBar className="h-9 w-full rounded-full" />
        </div>
      </section>
      <section className="overflow-hidden rounded-[20px] bg-muted">
        <div className="flex items-center gap-4 border-b border-border/60 px-4 py-2.5">
          {headWidths.map((w, i) => (
            <SkeletonBar key={i} className={`h-2.5 ${w}`} />
          ))}
        </div>
        {Array.from({length: 8}, (_, r) => (
          <div key={r} className="flex items-center gap-4 border-b border-border/40 px-4 py-2.5">
            {cellWidths.map((w, i) => (
              <SkeletonBar key={i} className={`h-3 ${w}`} />
            ))}
          </div>
        ))}
        <div className="flex items-center justify-between px-4 py-3">
          <SkeletonBar className="h-3 w-28" />
          <div className="flex gap-1">
            <SkeletonBar className="h-7 w-7 rounded-md" />
            <SkeletonBar className="h-7 w-7 rounded-md" />
          </div>
        </div>
      </section>
    </>
  );
}
