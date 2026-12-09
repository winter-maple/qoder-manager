'use client';

import {
  ArrowRightLeft,
  Brain,
  CheckCircle2,
  DatabaseZap,
  Gauge,
  Wrench,
  XCircle,
} from 'lucide-react';
import {Badge} from '@/components/ui/badge';
import {fmtLatency, fmtNumber} from '@/lib/format';
import {useT} from '@/lib/i18n/provider';
import type {AgentLogSummary, AgentTraceAttempt, RequestLog} from '@/lib/types';

export type TraceFilter = 'all' | 'tools' | 'switched' | 'thinking';

export function AgentInsightStrip({
  summary,
  traceFilter,
  onSelectFilter,
}: {
  summary?: AgentLogSummary;
  traceFilter: TraceFilter;
  onSelectFilter: (next: TraceFilter) => void;
}) {
  const t = useT();
  if (!summary || (summary.total_requests <= 0 && traceFilter === 'all')) return null;

  const toggle = (target: Exclude<TraceFilter, 'all'>) => {
    onSelectFilter(traceFilter === target ? 'all' : target);
  };

  return (
    <section className="grid grid-cols-2 gap-2.5 lg:grid-cols-4">
      {/* 1. Prompt Cache 命中率 & 换号失效对比 */}
      <div className="rounded-[18px] bg-muted px-4 py-3">
        <div className="flex items-center justify-between text-[11px] text-muted-foreground">
          <span className="flex items-center gap-1.5">
            <DatabaseZap className="h-3.5 w-3.5 text-emerald-500" />
            {t('logs.agentCacheHitRate')}
          </span>
          {summary.avg_ttft_ms != null && (
            <span className="font-mono text-[10px]">
              TTFT {fmtLatency(summary.avg_ttft_ms)}
            </span>
          )}
        </div>
        <div className="mt-1 flex items-baseline gap-2">
          <span className="font-mono text-lg font-semibold tabular-nums">
            {summary.cache_hit_rate != null ? `${summary.cache_hit_rate.toFixed(1)}%` : '—'}
          </span>
          {summary.sticky_cache_hit_rate != null && summary.switched_cache_hit_rate != null && (
            <span className="truncate font-mono text-[10px] text-muted-foreground">
              {t('logs.agentCacheStickyVsSwitch', {
                sticky: summary.sticky_cache_hit_rate.toFixed(0),
                switched: summary.switched_cache_hit_rate.toFixed(0),
              })}
            </span>
          )}
        </div>
      </div>

      {/* 2. 换号/重试轮次（可点击筛选） */}
      <button
        type="button"
        onClick={() => toggle('switched')}
        className={
          'rounded-[18px] px-4 py-3 text-left transition-colors ' +
          (traceFilter === 'switched'
            ? 'bg-amber-500/15 ring-1 ring-amber-500/40'
            : 'bg-muted hover:bg-muted/80')
        }
      >
        <div className="flex items-center justify-between text-[11px] text-muted-foreground">
          <span className="flex items-center gap-1.5">
            <ArrowRightLeft className="h-3.5 w-3.5 text-amber-500" />
            {t('logs.agentSwitchedTurns')}
          </span>
          {traceFilter === 'switched' && (
            <Badge variant="secondary" className="rounded-full text-[10px] text-amber-500">
              {t('logs.agentFilterActive')}
            </Badge>
          )}
        </div>
        <div className="mt-1 font-mono text-lg font-semibold tabular-nums">
          {fmtNumber(summary.switched_requests)}
        </div>
      </button>

      {/* 3. 工具调用轮次（可点击筛选） */}
      <button
        type="button"
        onClick={() => toggle('tools')}
        className={
          'rounded-[18px] px-4 py-3 text-left transition-colors ' +
          (traceFilter === 'tools'
            ? 'bg-sky-500/15 ring-1 ring-sky-500/40'
            : 'bg-muted hover:bg-muted/80')
        }
      >
        <div className="flex items-center justify-between text-[11px] text-muted-foreground">
          <span className="flex items-center gap-1.5">
            <Wrench className="h-3.5 w-3.5 text-sky-500" />
            {t('logs.agentToolTurns')}
          </span>
          {traceFilter === 'tools' && (
            <Badge variant="secondary" className="rounded-full text-[10px] text-sky-500">
              {t('logs.agentFilterActive')}
            </Badge>
          )}
        </div>
        <div className="mt-1 font-mono text-lg font-semibold tabular-nums">
          {fmtNumber(summary.tool_requests)}
        </div>
      </button>

      {/* 4. 含思考过程轮次（可点击筛选） */}
      <button
        type="button"
        onClick={() => toggle('thinking')}
        className={
          'rounded-[18px] px-4 py-3 text-left transition-colors ' +
          (traceFilter === 'thinking'
            ? 'bg-violet-500/15 ring-1 ring-violet-500/40'
            : 'bg-muted hover:bg-muted/80')
        }
      >
        <div className="flex items-center justify-between text-[11px] text-muted-foreground">
          <span className="flex items-center gap-1.5">
            <Brain className="h-3.5 w-3.5 text-violet-500" />
            {t('logs.agentThinkingTurns')}
          </span>
          {traceFilter === 'thinking' && (
            <Badge variant="secondary" className="rounded-full text-[10px] text-violet-500">
              {t('logs.agentFilterActive')}
            </Badge>
          )}
        </div>
        <div className="mt-1 font-mono text-lg font-semibold tabular-nums">
          {fmtNumber(summary.thinking_requests)}
        </div>
      </button>
    </section>
  );
}

function outcomeBadgeClass(attempt: AgentTraceAttempt): string {
  if (attempt.outcome === 'ok') {
    return 'bg-emerald-500/15 text-emerald-500';
  }
  if (attempt.outcome.includes('rate') || attempt.outcome.includes('queued')) {
    return 'bg-amber-500/15 text-amber-500';
  }
  return 'bg-red-500/15 text-red-500';
}

export function AgentTraceDrawerSection({log}: {log: RequestLog}) {
  const t = useT();
  const tr = log.trace;

  const ttft = log.first_token_ms ?? null;
  const total = Math.max(0, log.latency_ms || 0);
  const gen = tr?.gen_ms ?? (ttft != null && total >= ttft ? total - ttft : null);
  const ttftPct = ttft != null && total > 0 ? Math.min(100, Math.round((ttft / total) * 100)) : 0;
  const genPct =
    gen != null && total > 0
      ? Math.min(Math.max(0, 100 - ttftPct), Math.max(0, Math.round((gen / total) * 100)))
      : 0;

  const hit = log.cache_hit_tokens ?? 0;
  const miss = log.cache_miss_tokens ?? 0;
  const hasCache = typeof log.cache_hit_tokens === 'number' && (hit + miss) > 0;
  const cachePct = hasCache ? Math.round((hit / (hit + miss)) * 100) : 0;

  const attempts = tr?.attempts ?? [];
  const toolNames = tr?.tool_names ?? [];
  const hasTools = Boolean(tr?.output_has_tool_call || (tr?.tool_call_count ?? 0) > 0);
  const reasoningChars = tr?.output_reasoning_chars ?? 0;
  const reasoningTokens = tr?.reasoning_tokens ?? 0;
  const hasThinking = reasoningChars > 0 || reasoningTokens > 0;
  const switched = (tr?.account_switches ?? 0) > 0;

  return (
    <div className="space-y-3 border-b border-border/60 pb-4">
      {/* 顶部协议 & 策略标签行 */}
      <div className="flex flex-wrap items-center gap-1.5">
        {tr?.protocol && (
          <Badge variant="outline" className="rounded-full font-mono text-[10px]">
            {tr.protocol}
          </Badge>
        )}
        {tr?.route_strategy && (
          <Badge variant="secondary" className="rounded-full font-mono text-[10px]">
            {tr.route_strategy}
          </Badge>
        )}
        {tr?.route_rule && (
          <Badge variant="outline" className="rounded-full text-[10px]">
            {tr.route_rule}
          </Badge>
        )}
        {tr?.output_finish_reason && (
          <Badge variant="outline" className="rounded-full font-mono text-[10px]">
            finish:{tr.output_finish_reason}
          </Badge>
        )}
        {switched && (
          <Badge variant="secondary" className="rounded-full bg-amber-500/15 text-[10px] text-amber-500">
            <ArrowRightLeft className="mr-1 h-3 w-3" />
            {t('logs.agentSwitchBadge', {n: tr?.account_switches ?? 0})}
          </Badge>
        )}
      </div>

      {/* 1. 耗时拆解条（TTFT + 生成耗时） */}
      {total > 0 && (
        <div className="space-y-1.5 rounded-xl bg-muted/70 p-3">
          <div className="flex items-center justify-between text-[11px]">
            <span className="flex items-center gap-1 font-medium">
              <Gauge className="h-3.5 w-3.5 text-sky-500" />
              {t('logs.agentLatencyBreakdown')}
            </span>
            <span className="font-mono text-muted-foreground">
              {fmtLatency(total)}
              {typeof log.tokens_per_sec === 'number' && log.tokens_per_sec > 0
                ? ` · ${log.tokens_per_sec.toFixed(1)} tok/s`
                : ''}
            </span>
          </div>
          {ttft != null ? (
            <>
              <div className="flex h-2 w-full overflow-hidden rounded-full bg-background">
                <div className="bg-amber-500/80" style={{width: `${ttftPct}%`}} />
                <div className="bg-sky-500/80" style={{width: `${genPct}%`}} />
              </div>
              <div className="flex justify-between font-mono text-[10px] text-muted-foreground">
                <span>TTFT {fmtLatency(ttft)} ({ttftPct}%)</span>
                <span>{t('logs.agentGenTime')} {fmtLatency(gen ?? 0)} ({genPct}%)</span>
              </div>
            </>
          ) : null}
        </div>
      )}

      {/* 2. Prompt Cache 命中条与换号失效提示 */}
      {hasCache && (
        <div className="space-y-1.5 rounded-xl bg-muted/70 p-3">
          <div className="flex items-center justify-between text-[11px]">
            <span className="flex items-center gap-1 font-medium">
              <DatabaseZap className="h-3.5 w-3.5 text-emerald-500" />
              Prompt Cache
            </span>
            <span className="font-mono font-medium text-emerald-500">{cachePct}%</span>
          </div>
          <div className="flex h-2 w-full overflow-hidden rounded-full bg-amber-500/25">
            <div className="bg-emerald-500/85" style={{width: `${cachePct}%`}} />
          </div>
          <div className="flex justify-between font-mono text-[10px] text-muted-foreground">
            <span>Hit {fmtNumber(hit)}</span>
            <span>Miss {fmtNumber(miss)}</span>
          </div>
          {switched && cachePct < 50 && (
            <div className="rounded-lg bg-amber-500/10 px-2.5 py-1 text-[11px] text-amber-500">
              {t('logs.agentSwitchCacheHint')}
            </div>
          )}
        </div>
      )}

      {/* 3. 工具调用与思考摘要 */}
      {(hasTools || hasThinking || (tr?.output_content_chars ?? 0) > 0) && (
        <div className="space-y-2 rounded-xl bg-muted/70 p-3">
          <div className="flex flex-wrap items-center justify-between gap-2 text-[11px]">
            <span className="flex items-center gap-1 font-medium">
              <Wrench className="h-3.5 w-3.5 text-sky-500" />
              {t('logs.agentOutputSummary')}
            </span>
            <div className="flex items-center gap-2 font-mono text-[10px] text-muted-foreground">
              {hasThinking && (
                <span className="text-violet-400">
                  {reasoningChars > 0
                    ? t('logs.agentThinkingChars', {n: fmtNumber(reasoningChars)})
                    : t('logs.agentThinkingTokens', {n: fmtNumber(reasoningTokens)})}
                </span>
              )}
              {(tr?.output_content_chars ?? 0) > 0 && (
                <span>
                  {t('logs.agentContentChars', {n: fmtNumber(tr?.output_content_chars ?? 0)})}
                </span>
              )}
            </div>
          </div>
          {hasTools && (
            <div className="flex flex-wrap items-center gap-1.5">
              <span className="text-[10px] text-muted-foreground">
                {t('logs.agentToolsCalled', {n: tr?.tool_call_count || toolNames.length || 1})}
              </span>
              {toolNames.map((nm) => (
                <Badge key={nm} variant="secondary" className="rounded-full bg-sky-500/15 font-mono text-[10px] text-sky-400">
                  {nm}
                </Badge>
              ))}
            </div>
          )}
        </div>
      )}

      {/* 4. 选号 / 换号 / 重试时间线 */}
      {attempts.length > 0 && (
        <div className="space-y-2 rounded-xl bg-muted/70 p-3">
          <div className="flex items-center justify-between text-[11px]">
            <span className="flex items-center gap-1 font-medium">
              <ArrowRightLeft className="h-3.5 w-3.5 text-amber-500" />
              {t('logs.agentTimelineTitle')}
            </span>
            <span className="font-mono text-[10px] text-muted-foreground">
              {t('logs.agentAttemptsCount', {n: attempts.length})}
            </span>
          </div>
          <div className="space-y-1.5">
            {attempts.map((a, idx) => (
              <div
                key={`${a.uid}-${idx}`}
                className="flex items-start justify-between gap-2 rounded-lg bg-background/80 px-2.5 py-2 text-[11px]"
              >
                <div className="flex min-w-0 items-start gap-2">
                  {a.outcome === 'ok' ? (
                    <CheckCircle2 className="mt-0.5 h-3.5 w-3.5 shrink-0 text-emerald-500" />
                  ) : (
                    <XCircle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-amber-500" />
                  )}
                  <div className="min-w-0">
                    <div className="flex flex-wrap items-center gap-1.5">
                      <span className="font-mono text-[10px] text-muted-foreground">#{idx + 1}</span>
                      <span className="font-medium">{a.nickname || a.uid}</span>
                      <Badge variant="secondary" className={`rounded-full font-mono text-[10px] ${outcomeBadgeClass(a)}`}>
                        {a.outcome}{a.status && a.status !== 200 ? ` (${a.status})` : ''}
                      </Badge>
                      {a.host && (
                        <span className="font-mono text-[10px] text-muted-foreground">{a.host}</span>
                      )}
                    </div>
                    {a.reason && (
                      <div className="mt-0.5 break-all font-mono text-[10px] text-muted-foreground">
                        {a.reason}
                      </div>
                    )}
                  </div>
                </div>
                <span className="shrink-0 font-mono text-[10px] tabular-nums text-muted-foreground">
                  {fmtLatency(a.ms)}
                </span>
              </div>
            ))}
          </div>
        </div>
      )}
    </div>
  );
}
