'use client';

/**
 * 「设置 → 模型映射与参考价目」：Qoder 等值 Token 费用估算表（参考 OpenRouter 公开价）。
 *
 * 与 Qoder 官方积分消耗口径独立，仅用于在用量统计页把 Token 换算成等值美元参考估算；
 * 支持通过 usage/pricing-overrides.json 覆盖单价。
 */
import {useCallback, useEffect, useState} from 'react';
import {ExternalLink, Loader2, RefreshCw, Save, Trash2} from 'lucide-react';

import {settingsApi} from '@/lib/api';
import {fmtMoney} from '@/lib/format';
import {useT} from '@/lib/i18n/provider';
import {notify} from '@/lib/toast';
import type {PricingInfo, PricingVersion} from '@/lib/types';
import {Button} from '@/components/ui/button';
import {Textarea} from '@/components/ui/textarea';

type RateWithSource = PricingVersion['models'][string] & {source?: string};

/** 单价表（USD / 百万 tokens，无峰谷分时）。 */
function VersionTable({version, currency}: {version: PricingVersion; currency?: string}) {
  const t = useT();
  const cur = currency || 'USD';
  const rows = Object.entries(version.models ?? {}) as [string, RateWithSource][];
  return (
    <div className="overflow-x-auto">
      <table className="w-full min-w-[520px] text-xs">
        <thead>
          <tr className="text-left text-[11px] text-muted-foreground">
            <th className="py-1.5 pr-3 font-normal">{t('pricing.colModel')}</th>
            <th className="py-1.5 pr-3 font-normal">{t('pricing.colCacheHit')}</th>
            <th className="py-1.5 pr-3 font-normal">{t('pricing.colCacheMiss')}</th>
            <th className="py-1.5 pr-3 font-normal">{t('pricing.colOutput')}</th>
          </tr>
        </thead>
        <tbody>
          {rows.map(([key, rate]) => (
            <tr key={key} className="border-t border-border/40">
              <td className="py-2 pr-3">
                <div className="flex flex-wrap items-center gap-1.5">
                  <span className="font-medium text-foreground">
                    {rate.label || key}
                  </span>
                  {rate.label && (
                    <span className="font-mono text-[11px] text-muted-foreground">{key}</span>
                  )}
                  {rate.source === 'override' && (
                    <span className="rounded-full bg-amber-500/15 px-1.5 py-0.5 text-[10px] leading-3 text-amber-600 dark:text-amber-400">
                      已覆盖
                    </span>
                  )}
                </div>
              </td>
              {(['cache_hit', 'cache_miss', 'output'] as const).map((field) => {
                const v = rate[field]?.peak ?? rate[field]?.off_peak;
                return (
                  <td key={field} className="whitespace-nowrap py-2 pr-3 tabular-nums">
                    {v != null ? fmtMoney(v, cur) : '—'}
                  </td>
                );
              })}
            </tr>
          ))}
        </tbody>
      </table>
      <p className="mt-2.5 text-[11px] text-muted-foreground">
        单价单位：{cur} / 百万 tokens（不区分峰谷时段）；未列入本表的模型暂不折算等值费用（显示 —）。
      </p>
    </div>
  );
}

const OVERRIDE_PLACEHOLDER = `{
  "qmodel_latest": { "in": 1.2, "cached": 0.3, "out": 6.0 },
  "cmodel": { "in": 3.0, "cached": 0.75, "out": 15.0 }
}`;

export function PricingPanel() {
  const t = useT();
  const [info, setInfo] = useState<PricingInfo | null>(null);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [draft, setDraft] = useState('');
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const data = await settingsApi.pricing();
      setInfo(data);
      setDraft(data.has_override && data.override ? JSON.stringify(data.override, null, 2) : '');
      setError(null);
    } catch (exc) {
      setError(exc instanceof Error ? exc.message : String(exc));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const save = async () => {
    setSaving(true);
    try {
      let body: Record<string, unknown> | null = null;
      const text = draft.trim();
      if (text) {
        try {
          body = JSON.parse(text) as Record<string, unknown>;
        } catch {
          notify.err(t('pricing.invalidJson'));
          return;
        }
      }
      const next = await settingsApi.savePricing(body);
      setInfo(next);
      setDraft(next.has_override && next.override ? JSON.stringify(next.override, null, 2) : '');
      notify.ok(t('pricing.saved'));
    } catch (exc) {
      notify.err(exc instanceof Error ? exc.message : String(exc));
    } finally {
      setSaving(false);
    }
  };

  const clear = async () => {
    setSaving(true);
    try {
      const next = await settingsApi.savePricing(null);
      setInfo(next);
      setDraft('');
      notify.ok(t('pricing.cleared'));
    } catch (exc) {
      notify.err(exc instanceof Error ? exc.message : String(exc));
    } finally {
      setSaving(false);
    }
  };

  if (loading && !info) {
    return (
      <div className="flex items-center gap-2 rounded-[20px] bg-muted p-5 text-xs text-muted-foreground">
        <Loader2 className="h-4 w-4 animate-spin" />
        {t('common.loading')}
      </div>
    );
  }

  if (error && !info) {
    return (
      <div className="rounded-[20px] bg-muted p-5 text-xs text-muted-foreground">
        {t('state.partialFailed')}
        <Button variant="ghost" size="sm" className="ml-2 h-6 rounded-full" onClick={() => void load()}>
          <RefreshCw className="h-3.5 w-3.5" />
          {t('state.retry')}
        </Button>
      </div>
    );
  }

  if (!info) return null;

  const active = info.versions[info.versions.length - 1];
  const currency = (info as PricingInfo & {currency?: string}).currency || 'USD';

  return (
    <div className="space-y-4">
      <div className="rounded-[20px] bg-muted p-5 text-xs leading-6">
        <div className="mb-1.5 flex flex-wrap items-center justify-between gap-2">
          <span className="text-sm font-medium">等值费用参考价目（OpenRouter 公开价）</span>
          <span
            className={
              info.has_override
                ? 'rounded-full bg-amber-500/15 px-2.5 py-0.5 text-[11px] font-medium text-amber-600 dark:text-amber-400'
                : 'rounded-full bg-emerald-500/15 px-2.5 py-0.5 text-[11px] font-medium text-emerald-600 dark:text-emerald-400'
            }
          >
            {info.has_override ? '已启用自定义覆盖' : '内置默认价目'}
          </span>
        </div>
        <p className="text-muted-foreground">
          按每次调用的输入（区分缓存命中 / 未命中）与输出 Token 折算等值美元参考费用（{currency} / 百万 tokens），仅用于用量统计参考，与 Qoder 官方积分扣费口径无关。
        </p>
        {active?.source && active.source.startsWith('http') && (
          <div className="mt-2.5">
            <a
              href={active.source}
              target="_blank"
              rel="noreferrer"
              className="inline-flex items-center gap-1 text-muted-foreground underline-offset-2 hover:text-foreground hover:underline"
            >
              <ExternalLink className="h-3 w-3" />
              查看 OpenRouter 价目
            </a>
          </div>
        )}
      </div>

      <div className="rounded-[20px] bg-muted p-5">
        <div className="mb-3 text-sm font-medium">
          当前参考单价（{currency} / 百万 tokens）
        </div>
        {active && <VersionTable version={active} currency={currency} />}
      </div>

      <div className="rounded-[20px] bg-muted p-5">
        <div className="mb-1.5 text-sm font-medium">自定义价目覆盖</div>
        <p className="mb-3 text-[11px] leading-5 text-muted-foreground">
          写入 <code className="rounded bg-background px-1 py-0.5 font-mono">usage/pricing-overrides.json</code>，键可填模型 key（如 <code className="font-mono">qmodel_latest</code>）或模型显示名（如 <code className="font-mono">qwen3.7-max</code>），值为 <code className="font-mono">{'{"in", "cached", "out"}'}</code>（单位 USD / 百万 tokens）。保存立即生效，清空或点击还原即可恢复内置价目。
        </p>
        <Textarea
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          spellCheck={false}
          placeholder={OVERRIDE_PLACEHOLDER}
          className="min-h-[140px] font-mono text-[11px]"
        />
        <div className="mt-3 flex flex-wrap gap-2">
          <Button size="sm" className="rounded-full" disabled={saving} onClick={() => void save()}>
            {saving ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Save className="h-3.5 w-3.5" />}
            {t('common.save')}
          </Button>
          <Button
            size="sm"
            variant="outline"
            className="rounded-full"
            disabled={saving || !info.has_override}
            onClick={() => void clear()}
          >
            <Trash2 className="h-3.5 w-3.5" />
            {t('pricing.clearOverride')}
          </Button>
        </div>
      </div>
    </div>
  );
}
