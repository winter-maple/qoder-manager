'use client';

import {useCallback, useEffect, useMemo, useState} from 'react';
import {AlertTriangle, Clock, Eye, Loader2, RefreshCw, Save, Shuffle, Sparkles} from 'lucide-react';
import {errText, routingApi} from '@/lib/api';
import {useI18n} from '@/lib/i18n/provider';
import {translateBackendMessage} from '@/lib/i18n/tasklog';
import {useRealm} from '@/lib/realm-context';
import {notify} from '@/lib/toast';
import type {
  RoutingExpiringAccount,
  RoutingPolicy,
  RoutingPreviewResponse,
  RoutingStrategy,
} from '@/lib/types';
import {Badge} from '@/components/ui/badge';
import {Button} from '@/components/ui/button';
import {Input} from '@/components/ui/input';
import {Label} from '@/components/ui/label';
import {Switch} from '@/components/ui/switch';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';

const STRATEGY_ITEMS: {value: RoutingStrategy; labelKey: string}[] = [
  {value: 'round-robin', labelKey: 'settings.routingStratRoundRobin'},
  {value: 'expiring-first', labelKey: 'settings.routingStratExpiringFirst'},
  {value: 'weighted-round-robin', labelKey: 'settings.routingStratWeighted'},
  {value: 'fill-first', labelKey: 'settings.routingStratFillFirst'},
];

export function RoutingStrategyCard() {
  const {t} = useI18n();
  const {realm} = useRealm();
  const [loading, setLoading] = useState(true);
  const [loaded, setLoaded] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [strategy, setStrategy] = useState<RoutingStrategy>('round-robin');
  const [sessionAffinity, setSessionAffinity] = useState(true);
  const [expiringWindowDays, setExpiringWindowDays] = useState('0');
  const [requestRetry, setRequestRetry] = useState('0');
  const [maxRetryAccounts, setMaxRetryAccounts] = useState('0');
  const [revision, setRevision] = useState('');
  const [expiringAccounts, setExpiringAccounts] = useState<RoutingExpiringAccount[]>([]);

  const [previewModel, setPreviewModel] = useState('auto');
  const [previewBusy, setPreviewBusy] = useState(false);
  const [previewRes, setPreviewRes] = useState<RoutingPreviewResponse | null>(null);

  const loadRouting = useCallback(async () => {
    setLoading(true);
    setLoadError(null);
    try {
      const cfg = await routingApi.config();
      setStrategy(cfg.policy.strategy || 'round-robin');
      setSessionAffinity(Boolean(cfg.policy.session_affinity));
      setExpiringWindowDays(
        String(cfg.policy.expiring_window_days || cfg.limits_expiring_window_days || 0),
      );
      setRequestRetry(String(cfg.policy.request_retry ?? 0));
      setMaxRetryAccounts(String(cfg.policy.max_retry_accounts ?? 0));
      setRevision(cfg.revision || '');
      setExpiringAccounts(cfg.expiring_accounts || []);
      setLoaded(true);
    } catch (e) {
      const msg = translateBackendMessage(errText(e));
      setLoaded(false);
      setLoadError(msg);
      notify.err(msg);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadRouting();
  }, [loadRouting]);

  // Clear realm-specific preview when topbar realm switches so stale cross-realm shares are not shown
  useEffect(() => {
    setPreviewRes(null);
  }, [realm]);

  const scopedExpiringAccounts = useMemo(() => {
    const targetRealm = realm === 'global' ? 'global' : 'cn';
    return expiringAccounts.filter((acc) => !acc.realm || acc.realm === targetRealm);
  }, [expiringAccounts, realm]);

  function buildDraftPolicy(): RoutingPolicy {
    return {
      strategy,
      session_affinity: sessionAffinity,
      expiring_window_days: Math.max(0, Math.min(365, parseInt(expiringWindowDays, 10) || 0)),
      request_retry: Math.max(0, Math.min(3, parseInt(requestRetry, 10) || 0)),
      max_retry_accounts: Math.max(0, Math.min(256, parseInt(maxRetryAccounts, 10) || 0)),
    };
  }

  async function handleSave() {
    if (!loaded) return;
    setSaving(true);
    try {
      const policy = buildDraftPolicy();
      const saved = await routingApi.save({policy, revision: revision || undefined});
      setRevision(saved.revision || '');
      setExpiringAccounts(saved.expiring_accounts || []);
      notify.ok(t('settings.routingSaved'));
    } catch (e) {
      notify.err(translateBackendMessage(errText(e)));
    } finally {
      setSaving(false);
    }
  }

  async function handlePreview() {
    setPreviewBusy(true);
    try {
      const res = await routingApi.preview({
        model: previewModel.trim() || 'auto',
        realm,
        draft: {policy: buildDraftPolicy()},
      });
      setPreviewRes(res);
    } catch (e) {
      notify.err(translateBackendMessage(errText(e)));
    } finally {
      setPreviewBusy(false);
    }
  }

  return (
    <section className="space-y-4 rounded-[20px] bg-muted p-5">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <div className="flex flex-wrap items-center gap-2">
            <h2 className="flex items-center gap-1.5 text-sm font-medium">
              <Shuffle className="h-4 w-4" />
              {t('settings.routingTitle')}
            </h2>
            {strategy === 'expiring-first' && (
              <Badge variant="secondary" className="rounded-full bg-amber-500/15 text-[11px] text-amber-500">
                <Sparkles className="mr-1 h-3 w-3" />
                {t('settings.routingStratExpiringFirst')}
              </Badge>
            )}
          </div>
          <p className="text-xs text-muted-foreground">{t('settings.routingDesc')}</p>
        </div>
        <Button
          size="sm"
          className="rounded-full"
          disabled={saving || loading || !loaded}
          onClick={() => void handleSave()}
        >
          {saving ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Save className="h-3.5 w-3.5" />}
          {t('settings.routingSave')}
        </Button>
      </div>

      {loading ? (
        <div className="flex items-center gap-2 py-4 text-xs text-muted-foreground">
          <Loader2 className="h-3.5 w-3.5 animate-spin" />
          {t('common.loading')}
        </div>
      ) : !loaded ? (
        <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-red-500/25 bg-red-500/5 px-3.5 py-3 text-xs text-red-500">
          <div className="flex items-center gap-2">
            <AlertTriangle className="h-4 w-4 shrink-0" />
            <span>{loadError || t('state.loadFailed')}</span>
          </div>
          <Button size="sm" variant="outline" className="h-7 rounded-full text-xs" onClick={() => void loadRouting()}>
            <RefreshCw className="h-3 w-3" />
            {t('state.retry')}
          </Button>
        </div>
      ) : (
        <>
          <div className="grid grid-cols-1 gap-4 md:grid-cols-2 lg:grid-cols-4">
            <div className="space-y-1.5">
              <Label className="text-xs text-muted-foreground">{t('settings.routingStrategyLabel')}</Label>
              <Select
                value={strategy}
                onValueChange={(v) => {
                  const next = v as RoutingStrategy;
                  setStrategy(next);
                  if (next === 'expiring-first' && (parseInt(expiringWindowDays, 10) || 0) <= 0) {
                    setExpiringWindowDays('14');
                  }
                }}
              >
                <SelectTrigger className="bg-background text-xs">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {STRATEGY_ITEMS.map((opt) => (
                    <SelectItem key={opt.value} value={opt.value}>
                      {t(opt.labelKey)}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>

            <div className="space-y-1.5">
              <Label className="text-xs text-muted-foreground">{t('settings.routingExpWindowLabel')}</Label>
              <Input
                type="number"
                min={0}
                max={365}
                value={expiringWindowDays}
                onChange={(e) => setExpiringWindowDays(e.target.value)}
                className="bg-background font-mono text-xs"
              />
            </div>

            <div className="space-y-1.5">
              <Label className="text-xs text-muted-foreground">{t('settings.routingRetryLabel')}</Label>
              <Input
                type="number"
                min={0}
                max={3}
                value={requestRetry}
                onChange={(e) => setRequestRetry(e.target.value)}
                className="bg-background font-mono text-xs"
              />
            </div>

            <div className="space-y-1.5">
              <Label className="text-xs text-muted-foreground">{t('settings.routingMaxRetryAccLabel')}</Label>
              <Input
                type="number"
                min={0}
                max={256}
                value={maxRetryAccounts}
                onChange={(e) => setMaxRetryAccounts(e.target.value)}
                className="bg-background font-mono text-xs"
              />
            </div>
          </div>

          <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl bg-background/60 px-3.5 py-2.5">
            <div>
              <div className="text-xs font-medium">{t('settings.routingAffinityLabel')}</div>
              <div className="text-[11px] text-muted-foreground">{t('settings.routingAffinityDesc')}</div>
            </div>
            <Switch checked={sessionAffinity} onCheckedChange={setSessionAffinity} />
          </div>

          {/* 检测到临期积分的账号列表（按当前区域过滤并标注区域） */}
          {scopedExpiringAccounts.length > 0 && (
            <div className="space-y-2 rounded-xl bg-background/60 p-3">
              <div className="flex items-center gap-1.5 text-xs font-medium text-amber-500">
                <Clock className="h-3.5 w-3.5" />
                {t('settings.routingExpAccountsTitle', {n: scopedExpiringAccounts.length})}
              </div>
              <div className="flex flex-wrap gap-2">
                {scopedExpiringAccounts.map((acc) => (
                  <div
                    key={acc.uid}
                    className="flex items-center gap-2 rounded-lg border border-amber-500/25 bg-amber-500/5 px-2.5 py-1.5 text-[11px]"
                  >
                    <span className="font-medium text-foreground">{acc.nickname}</span>
                    {acc.realm && (
                      <Badge variant="outline" className="rounded-full text-[10px]">
                        {acc.realm === 'global' ? 'INTL' : 'CN'}
                      </Badge>
                    )}
                    <Badge variant="outline" className="rounded-full text-[10px]">
                      {acc.soonest_days.toFixed(1)}d
                    </Badge>
                    <span className="font-mono text-muted-foreground">
                      {acc.expiring_remain} cr
                    </span>
                    {acc.matched_exclusive && (
                      <Badge variant="secondary" className="rounded-full bg-amber-500/15 text-[10px] text-amber-500">
                        SOTA
                      </Badge>
                    )}
                  </div>
                ))}
              </div>
            </div>
          )}

          {/* 实时模拟路由权重预览 */}
          <div className="space-y-2 pt-1">
            <div className="flex flex-wrap items-center gap-2">
              <Input
                value={previewModel}
                onChange={(e) => setPreviewModel(e.target.value)}
                placeholder="auto / claude-sonnet-4-5"
                className="h-8 max-w-xs bg-background font-mono text-xs"
              />
              <Button
                size="sm"
                variant="outline"
                className="rounded-full"
                disabled={previewBusy}
                onClick={() => void handlePreview()}
              >
                {previewBusy ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Eye className="h-3.5 w-3.5" />}
                {t('settings.routingPreviewBtn')}
              </Button>
            </div>

            {previewRes && (
              <div className="space-y-2 rounded-xl bg-background/70 p-3 text-xs">
                {previewRes.blocked_reason ? (
                  <div className="text-amber-500">{previewRes.blocked_reason}</div>
                ) : (
                  previewRes.tiers.map((tier) => (
                    <div key={tier.id} className="space-y-1">
                      <div className="flex items-center gap-2 text-[11px] font-medium text-muted-foreground">
                        <span>{tier.name}</span>
                        <Badge variant="outline" className="rounded-full text-[10px]">
                          {tier.state}
                        </Badge>
                        <span className="font-mono">{previewRes.strategy}</span>
                      </div>
                      <div className="grid gap-1 sm:grid-cols-2">
                        {tier.members.filter((m) => m.allowed).map((m) => (
                          <div
                            key={m.uid}
                            className="flex items-center justify-between gap-2 rounded-lg bg-muted/60 px-2.5 py-1.5 text-[11px]"
                          >
                            <div className="flex min-w-0 items-center gap-1.5">
                              <span className={m.ready ? 'h-2 w-2 rounded-full bg-emerald-500' : 'h-2 w-2 rounded-full bg-muted-foreground/40'} />
                              <span className="truncate font-medium">{m.nickname || m.uid.slice(0, 8)}</span>
                              {m.soonest_expiring_days != null && (
                                <Badge variant="outline" className="rounded-full text-[10px] text-amber-500">
                                  {m.soonest_expiring_days.toFixed(1)}d
                                </Badge>
                              )}
                              {m.matched_exclusive && (
                                <Badge variant="secondary" className="rounded-full bg-amber-500/15 text-[10px] text-amber-500">
                                  SOTA
                                </Badge>
                              )}
                            </div>
                            <span className="font-mono text-muted-foreground">
                              {m.ready ? `${Number(m.share ?? 0).toFixed(1)}%` : '—'}
                            </span>
                          </div>
                        ))}
                      </div>
                    </div>
                  ))
                )}
              </div>
            )}
          </div>
        </>
      )}
    </section>
  );
}
