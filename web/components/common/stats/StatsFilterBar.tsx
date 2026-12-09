'use client';

import {CalendarDays, ChevronDown, SlidersHorizontal, X} from 'lucide-react';
import {Button} from '@/components/ui/button';
import {Input} from '@/components/ui/input';
import {Popover, PopoverContent, PopoverTrigger} from '@/components/ui/popover';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import {fmtNumber} from '@/lib/format';
import {useT} from '@/lib/i18n/provider';
import {channelMeta} from '@/lib/stats-overview';
import type {StatsOverviewFacets} from '@/lib/types';
import {cn} from '@/lib/utils';

export interface StatsFilterBarProps {
  days: string;
  onDaysChange: (v: string) => void;
  customStart: string;
  customEnd: string;
  onCustomStartChange: (v: string) => void;
  onCustomEndChange: (v: string) => void;
  todayKey: string;
  channel: string;
  onChannelChange: (v: string) => void;
  model: string;
  onModelChange: (v: string) => void;
  account: string;
  onAccountChange: (v: string) => void;
  keyId: string;
  onKeyIdChange: (v: string) => void;
  facets?: StatsOverviewFacets | null;
}

const ALL_VALUE = '__all__';

export function StatsFilterBar({
  days,
  onDaysChange,
  customStart,
  customEnd,
  onCustomStartChange,
  onCustomEndChange,
  todayKey,
  channel,
  onChannelChange,
  model,
  onModelChange,
  account,
  onAccountChange,
  keyId,
  onKeyIdChange,
  facets,
}: StatsFilterBarProps) {
  const t = useT();
  const channels = facets?.channels ?? [];
  const models = facets?.models ?? [];
  const accounts = facets?.accounts ?? [];
  const keys = facets?.keys ?? [];

  const subFilterCount = (model ? 1 : 0) + (account ? 1 : 0) + (keyId ? 1 : 0);
  const hasAnyFilter = Boolean(channel || model || account || keyId);

  const selectedAccountLabel =
    accounts.find((a) => a.value === account)?.label || account.slice(0, 8);
  const selectedKeyLabel =
    keys.find((k) => k.value === keyId)?.label || keyId;

  const clearAll = () => {
    onChannelChange('');
    onModelChange('');
    onAccountChange('');
    onKeyIdChange('');
  };

  return (
    <div className="flex flex-wrap items-center gap-2">
      {/* Time range selector */}
      <Select value={days} onValueChange={onDaysChange}>
        <SelectTrigger
          className="h-8 w-auto min-w-[110px] gap-1.5 rounded-lg border-border/70 bg-card px-2.5 text-xs font-medium"
          aria-label={t('stats.ccsRangeAria')}
        >
          <CalendarDays className="h-3.5 w-3.5 text-muted-foreground" aria-hidden="true" />
          <SelectValue />
        </SelectTrigger>
        <SelectContent>
          <SelectItem value="1">{t('stats.today')}</SelectItem>
          <SelectItem value="yesterday">{t('stats.yesterday')}</SelectItem>
          <SelectItem value="7">{t('stats.last7')}</SelectItem>
          <SelectItem value="30">{t('stats.last30')}</SelectItem>
          <SelectItem value="90">{t('stats.last90')}</SelectItem>
          <SelectItem value="0">{t('stats.ccsRangeAll')}</SelectItem>
          <SelectItem value="custom">{t('stats.customRange')}</SelectItem>
        </SelectContent>
      </Select>

      {days === 'custom' && (
        <div className="flex items-center gap-1.5">
          <Input
            type="date"
            value={customStart}
            max={customEnd || todayKey}
            onChange={(e) => onCustomStartChange(e.target.value)}
            aria-label={t('stats.startDate')}
            className="h-8 w-[132px] rounded-lg bg-card text-xs tabular-nums"
          />
          <span className="text-xs text-muted-foreground">—</span>
          <Input
            type="date"
            value={customEnd}
            min={customStart || undefined}
            max={todayKey}
            onChange={(e) => onCustomEndChange(e.target.value)}
            aria-label={t('stats.endDate')}
            className="h-8 w-[132px] rounded-lg bg-card text-xs tabular-nums"
          />
        </div>
      )}

      {/* Channel segmented pill bar */}
      <div className="h-4 w-px bg-border/70 hidden sm:block" aria-hidden="true" />
      <div
        role="group"
        aria-label={t('stats.ccsChannelFilterAria')}
        className="flex items-center gap-1 overflow-x-auto rounded-lg border border-border/70 bg-card p-0.5 hide-scrollbar"
      >
        <button
          type="button"
          onClick={() => onChannelChange('')}
          aria-pressed={!channel}
          className={cn(
            'h-7 shrink-0 rounded-md px-2.5 text-xs font-medium transition-colors',
            !channel
              ? 'bg-secondary text-foreground shadow-2xs'
              : 'text-muted-foreground hover:text-foreground',
          )}
        >
          {t('common.all')}
        </button>
        {channels.map((ch) => {
          const meta = channelMeta(ch.value);
          const active = channel === ch.value;
          return (
            <button
              key={ch.value}
              type="button"
              onClick={() => onChannelChange(active ? '' : ch.value)}
              aria-pressed={active}
              title={`${meta.label} (${fmtNumber(ch.requests)})`}
              className={cn(
                'inline-flex h-7 shrink-0 items-center gap-1.5 rounded-md px-2 text-xs transition-colors',
                active
                  ? 'bg-secondary text-foreground shadow-2xs'
                  : 'text-muted-foreground hover:bg-muted/50 hover:text-foreground',
              )}
            >
              <span
                className="inline-flex h-4 w-4 items-center justify-center rounded text-[9px] font-bold text-white"
                style={{backgroundColor: meta.color}}
                aria-hidden="true"
              >
                {meta.short}
              </span>
              <span className="hidden md:inline">{meta.label}</span>
            </button>
          );
        })}
      </div>

      {/* Combined Account / Model / Key popover filter */}
      <div className="h-4 w-px bg-border/70 hidden sm:block" aria-hidden="true" />
      <Popover>
        <PopoverTrigger asChild>
          <Button
            type="button"
            variant="outline"
            size="sm"
            className={cn(
              'h-8 gap-1.5 rounded-lg border-border/70 bg-card px-2.5 text-xs font-medium',
              subFilterCount > 0 && 'border-foreground/30 text-foreground',
            )}
          >
            <SlidersHorizontal className="h-3.5 w-3.5 text-muted-foreground" aria-hidden="true" />
            <span>{t('stats.ccsEntityFilter')}</span>
            {subFilterCount > 0 && (
              <span className="inline-flex h-4 min-w-4 items-center justify-center rounded-full bg-foreground/15 px-1 text-[10px] font-semibold tabular-nums">
                {subFilterCount}
              </span>
            )}
            <ChevronDown className="h-3 w-3 text-muted-foreground" aria-hidden="true" />
          </Button>
        </PopoverTrigger>
        <PopoverContent align="start" className="w-72 space-y-3 rounded-xl p-3.5">
          <div className="flex items-center justify-between">
            <span className="text-xs font-semibold text-foreground">
              {t('stats.ccsEntityFilter')}
            </span>
            {subFilterCount > 0 && (
              <button
                type="button"
                onClick={() => {
                  onModelChange('');
                  onAccountChange('');
                  onKeyIdChange('');
                }}
                className="text-[11px] text-muted-foreground underline-offset-2 hover:text-foreground hover:underline"
              >
                {t('stats.ccsResetFilters')}
              </button>
            )}
          </div>

          <div className="space-y-1.5">
            <label className="block text-[11px] text-muted-foreground">
              {t('stats.ccsTabAccounts')}
            </label>
            <Select
              value={account || ALL_VALUE}
              onValueChange={(v) => onAccountChange(v === ALL_VALUE ? '' : v)}
            >
              <SelectTrigger className="h-8 text-xs">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value={ALL_VALUE}>{t('stats.ccsAllAccounts')}</SelectItem>
                {accounts.map((a) => (
                  <SelectItem key={a.value} value={a.value}>
                    <span className="flex items-center justify-between gap-2">
                      <span className="truncate">{a.label || a.value}</span>
                      <span className="text-[10px] text-muted-foreground tabular-nums">
                        {fmtNumber(a.requests)}
                      </span>
                    </span>
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>

          <div className="space-y-1.5">
            <label className="block text-[11px] text-muted-foreground">
              {t('stats.ccsTabModels')}
            </label>
            <Select
              value={model || ALL_VALUE}
              onValueChange={(v) => onModelChange(v === ALL_VALUE ? '' : v)}
            >
              <SelectTrigger className="h-8 text-xs">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value={ALL_VALUE}>{t('stats.ccsAllModels')}</SelectItem>
                {models.map((m) => (
                  <SelectItem key={m.value} value={m.value}>
                    <span className="flex items-center justify-between gap-2">
                      <span className="truncate font-mono">{m.value}</span>
                      <span className="text-[10px] text-muted-foreground tabular-nums">
                        {fmtNumber(m.requests)}
                      </span>
                    </span>
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>

          <div className="space-y-1.5">
            <label className="block text-[11px] text-muted-foreground">
              {t('stats.ccsTabKeys')}
            </label>
            <Select
              value={keyId || ALL_VALUE}
              onValueChange={(v) => onKeyIdChange(v === ALL_VALUE ? '' : v)}
            >
              <SelectTrigger className="h-8 text-xs">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value={ALL_VALUE}>{t('stats.ccsAllKeys')}</SelectItem>
                {keys.map((k) => (
                  <SelectItem key={k.value} value={k.value}>
                    <span className="flex items-center justify-between gap-2">
                      <span className="truncate">{k.label || k.value}</span>
                      <span className="text-[10px] text-muted-foreground tabular-nums">
                        {fmtNumber(k.requests)}
                      </span>
                    </span>
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>
        </PopoverContent>
      </Popover>

      {/* Active filter tags for fast visual clarity and one-click clear */}
      {account && (
        <button
          type="button"
          onClick={() => onAccountChange('')}
          className="inline-flex h-7 items-center gap-1 rounded-full border border-border/70 bg-secondary/70 px-2.5 text-[11px] text-foreground transition-colors hover:bg-secondary"
        >
          <span className="text-muted-foreground">{t('stats.ccsTabAccounts')}:</span>
          <span className="max-w-[120px] truncate font-medium">{selectedAccountLabel}</span>
          <X className="h-3 w-3 text-muted-foreground" aria-hidden="true" />
        </button>
      )}
      {model && (
        <button
          type="button"
          onClick={() => onModelChange('')}
          className="inline-flex h-7 items-center gap-1 rounded-full border border-border/70 bg-secondary/70 px-2.5 text-[11px] text-foreground transition-colors hover:bg-secondary"
        >
          <span className="text-muted-foreground">{t('stats.ccsTabModels')}:</span>
          <span className="max-w-[140px] truncate font-mono font-medium">{model}</span>
          <X className="h-3 w-3 text-muted-foreground" aria-hidden="true" />
        </button>
      )}
      {keyId && (
        <button
          type="button"
          onClick={() => onKeyIdChange('')}
          className="inline-flex h-7 items-center gap-1 rounded-full border border-border/70 bg-secondary/70 px-2.5 text-[11px] text-foreground transition-colors hover:bg-secondary"
        >
          <span className="text-muted-foreground">{t('stats.ccsTabKeys')}:</span>
          <span className="max-w-[120px] truncate font-medium">{selectedKeyLabel}</span>
          <X className="h-3 w-3 text-muted-foreground" aria-hidden="true" />
        </button>
      )}
      {hasAnyFilter && (
        <button
          type="button"
          onClick={clearAll}
          className="text-xs text-muted-foreground underline-offset-2 transition-colors hover:text-foreground hover:underline"
        >
          {t('stats.ccsResetFilters')}
        </button>
      )}
    </div>
  );
}
