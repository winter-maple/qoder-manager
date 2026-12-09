import type {RequestLog, StatsMetricKey, StatsOverviewPoint} from './types';

export interface ChannelVisual {
  key: string;
  label: string;
  short: string;
  /** Hex / CSS color used for small icon badges and pills */
  color: string;
}

const CHANNEL_MAP: Record<string, ChannelVisual> = {
  claude: {key: 'claude', label: 'Claude Code', short: 'CC', color: '#f97316'},
  codex: {key: 'codex', label: 'Codex', short: 'CX', color: '#a855f7'},
  opencode: {key: 'opencode', label: 'OpenCode', short: 'OC', color: '#22c55e'},
  cursor: {key: 'cursor', label: 'Cursor', short: 'CR', color: '#38bdf8'},
  vscode: {key: 'vscode', label: 'VS Code', short: 'VS', color: '#3b82f6'},
  cherry: {key: 'cherry', label: 'Cherry', short: 'CH', color: '#ec4899'},
  cline: {key: 'cline', label: 'Cline', short: 'CL', color: '#14b8a6'},
  qoder: {key: 'qoder', label: 'Qoder', short: 'QD', color: '#6366f1'},
  web: {key: 'web', label: 'Web', short: 'WB', color: '#06b6d4'},
  api: {key: 'api', label: 'API', short: 'AP', color: '#eab308'},
  other: {key: 'other', label: 'Other', short: 'OT', color: '#94a3b8'},
};

export function channelMeta(channel: string | null | undefined): ChannelVisual {
  const key = (channel || 'other').trim().toLowerCase() || 'other';
  const hit = CHANNEL_MAP[key];
  if (hit) return hit;
  return {
    key,
    label: key.toUpperCase(),
    short: key.slice(0, 2).toUpperCase(),
    color: '#94a3b8',
  };
}

/** CC Switch-style crisp token formatting: 0 / 2,410 / 418K / 2.05M / 360M / 1.24B */
export function fmtCcsTokens(n: number | null | undefined): string {
  if (n === null || n === undefined || !Number.isFinite(n)) return '—';
  const v = Math.max(0, Math.round(n));
  if (v < 10_000) return v.toLocaleString('en-US');
  if (v < 1_000_000) {
    const k = v / 1_000;
    return k < 100 ? `${stripTrailingZeros(k.toFixed(1))}K` : `${Math.round(k)}K`;
  }
  if (v < 1_000_000_000) {
    const m = v / 1_000_000;
    if (m < 10) return `${stripTrailingZeros(m.toFixed(2))}M`;
    if (m < 100) return `${stripTrailingZeros(m.toFixed(1))}M`;
    return `${Math.round(m)}M`;
  }
  const b = v / 1_000_000_000;
  return `${stripTrailingZeros(b.toFixed(2))}B`;
}

function stripTrailingZeros(s: string): string {
  if (!s.includes('.')) return s;
  return s.replace(/\.?0+$/, '');
}

/** Primary display USD for KPI hero & dense table rows */
export function fmtDisplayUsd(cost: number | null | undefined): string {
  if (cost === null || cost === undefined || !Number.isFinite(cost)) return '—';
  if (cost === 0) return '$0.00';
  const abs = Math.abs(cost);
  if (abs >= 1) return `$${cost.toFixed(2)}`;
  if (abs >= 0.0001) return `$${cost.toFixed(4)}`;
  return `$${cost.toFixed(6)}`;
}

/** Exact 6-decimal USD string for the subtle pill next to Total Cost */
export function fmtExactUsd(cost: number | null | undefined): string | null {
  if (cost === null || cost === undefined || !Number.isFinite(cost)) return null;
  return `$${cost.toFixed(6)}`;
}

export function fmtHitRate(rate: number | null | undefined): string {
  if (rate === null || rate === undefined || !Number.isFinite(rate)) return '—';
  return `${rate.toFixed(1)}%`;
}

export function fmtLogSpeed(tps: number | null | undefined): string {
  if (tps === null || tps === undefined || !Number.isFinite(tps) || tps <= 0) return '—';
  const rounded = tps >= 10 ? String(Math.round(tps)) : tps.toFixed(1);
  return `≈${rounded} tok/s`;
}

export function fmtLogDuration(ms: number | null | undefined): string {
  if (ms === null || ms === undefined || !Number.isFinite(ms) || ms <= 0) return '—';
  if (ms < 1000) return `${Math.round(ms)}ms`;
  return `≈${(ms / 1000).toFixed(1)}s`;
}

/** Format request timestamp concisely for the dense log table */
export function fmtLogTime(ts: number | null | undefined, singleDay: boolean): string {
  if (!ts || !Number.isFinite(ts)) return '—';
  const ms = ts > 1e12 ? ts : ts * 1000;
  const d = new Date(ms);
  const pad = (v: number) => String(v).padStart(2, '0');
  const hms = `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
  if (singleDay) return hms;
  return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${hms}`;
}

export function logRowNewInput(log: Pick<RequestLog, 'prompt_tokens' | 'cache_hit_tokens' | 'cache_miss_tokens'>): number {
  if (log.cache_miss_tokens != null) return Math.max(0, log.cache_miss_tokens);
  if (log.cache_hit_tokens != null) return Math.max(0, log.prompt_tokens - log.cache_hit_tokens);
  return Math.max(0, log.prompt_tokens);
}

export function logRowHitRate(log: Pick<RequestLog, 'prompt_tokens' | 'cache_hit_tokens'>): number | null {
  if (log.cache_hit_tokens == null) return null;
  const denom = Math.max(log.prompt_tokens, log.cache_hit_tokens);
  if (denom <= 0) return null;
  return Math.round((log.cache_hit_tokens * 1000) / denom) / 10;
}

export function metricValueOf(point: StatsOverviewPoint, metric: StatsMetricKey): number {
  if (metric === 'cost') return point.cost ?? 0;
  if (metric === 'requests') return point.requests ?? 0;
  if (metric === 'tokens') return point.tokens ?? 0;
  return point.cache_hit_rate ?? 0;
}

export function overviewTickInterval(count: number, granularity: 'hour' | 'day'): number {
  if (granularity === 'hour') return 1; // 24h -> show every 2nd tick (00:00, 02:00, ...)
  if (count <= 10) return 0;
  if (count <= 21) return 1;
  if (count <= 45) return 3;
  if (count <= 100) return 6;
  return Math.max(1, Math.floor(count / 12));
}

export function metricChartAxisTick(v: number, metric: StatsMetricKey): string {
  if (!Number.isFinite(v)) return '';
  if (metric === 'cost') {
    if (v === 0) return '$0';
    if (v >= 10) return `$${Math.round(v)}`;
    if (v >= 1) return `$${stripTrailingZeros(v.toFixed(1))}`;
    return `$${stripTrailingZeros(v.toFixed(3))}`;
  }
  if (metric === 'cache_hit_rate') return `${Math.round(v)}%`;
  if (metric === 'tokens') return fmtCcsTokens(v);
  if (v >= 1000) return fmtCcsTokens(v);
  return String(Math.round(v));
}
