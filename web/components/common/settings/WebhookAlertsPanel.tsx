'use client';

import {useCallback, useEffect, useState} from 'react';
import {
  Bell,
  CheckCircle2,
  Loader2,
  Plus,
  RefreshCw,
  Save,
  Send,
  ShieldAlert,
  Trash2,
  XCircle,
} from 'lucide-react';
import {errText, webhookApi} from '@/lib/api';
import {useI18n} from '@/lib/i18n/provider';
import {translateBackendMessage} from '@/lib/i18n/tasklog';
import {notify} from '@/lib/toast';
import {ConfirmDialog} from '@/components/common/layout/ConfirmDialog';
import type {
  WebhookChannelType,
  WebhookConfigResponse,
  WebhookDelivery,
  WebhookEventType,
  WebhookTargetPayload,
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

const CHANNEL_OPTIONS: {value: WebhookChannelType; labelKey: string; placeholder: string; supportsSecret: boolean}[] = [
  {value: 'generic', labelKey: 'settings.webhookChanGeneric', placeholder: 'https://hooks.example.com/qoder2api', supportsSecret: true},
  {value: 'feishu', labelKey: 'settings.webhookChanFeishu', placeholder: 'https://open.feishu.cn/open-apis/bot/v2/hook/...', supportsSecret: true},
  {value: 'dingtalk', labelKey: 'settings.webhookChanDingtalk', placeholder: 'https://oapi.dingtalk.com/robot/send?access_token=...', supportsSecret: true},
  {value: 'wecom', labelKey: 'settings.webhookChanWecom', placeholder: 'https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=...', supportsSecret: false},
  {value: 'telegram', labelKey: 'settings.webhookChanTelegram', placeholder: 'https://api.telegram.org/bot<TOKEN>/sendMessage', supportsSecret: false},
  {value: 'discord', labelKey: 'settings.webhookChanDiscord', placeholder: 'https://discord.com/api/webhooks/<ID>/<TOKEN>', supportsSecret: false},
  {value: 'bark', labelKey: 'settings.webhookChanBark', placeholder: 'https://api.day.app/<DEVICE_KEY>', supportsSecret: false},
];

const EVENT_ITEMS: {key: WebhookEventType; labelKey: string; descKey: string}[] = [
  {key: 'needs_relogin', labelKey: 'settings.webhookEvRelogin', descKey: 'settings.webhookEvReloginDesc'},
  {key: 'account_risk', labelKey: 'settings.webhookEvRisk', descKey: 'settings.webhookEvRiskDesc'},
  {key: 'credits_low', labelKey: 'settings.webhookEvCreditsLow', descKey: 'settings.webhookEvCreditsLowDesc'},
  {key: 'credits_expiring', labelKey: 'settings.webhookEvCreditsExp', descKey: 'settings.webhookEvCreditsExpDesc'},
  {key: 'token_expiring', labelKey: 'settings.webhookEvTokenExp', descKey: 'settings.webhookEvTokenExpDesc'},
  {key: 'checkin_summary', labelKey: 'settings.webhookEvCheckin', descKey: 'settings.webhookEvCheckinDesc'},
];

const DEFAULT_EVENTS: Record<WebhookEventType, boolean> = {
  needs_relogin: true,
  account_risk: true,
  credits_low: true,
  credits_expiring: true,
  token_expiring: true,
  checkin_summary: true,
};

interface TargetRow {
  localId: string;
  id?: string;
  name: string;
  type: WebhookChannelType;
  enabled: boolean;
  url: string;
  urlMasked: string;
  urlConfigured: boolean;
  secret: string;
  secretSet: boolean;
  clearSecret: boolean;
  chatId: string;
  useProxy: boolean;
  events: WebhookEventType[];
}

function toTargetRow(src: WebhookConfigResponse['targets'][number]): TargetRow {
  return {
    localId: src.id,
    id: src.id,
    name: src.name,
    type: src.type,
    enabled: src.enabled,
    url: '',
    urlMasked: src.url_masked,
    urlConfigured: src.url_configured,
    secret: '',
    secretSet: src.secret_set,
    clearSecret: false,
    chatId: src.chat_id || '',
    useProxy: Boolean(src.use_proxy),
    events: Array.isArray(src.events) ? src.events : [],
  };
}

function toPayload(row: TargetRow): WebhookTargetPayload {
  return {
    id: row.id,
    name: row.name.trim() || row.type,
    type: row.type,
    enabled: row.enabled,
    url: row.url.trim() || row.urlMasked,
    secret: row.secret.trim() || undefined,
    clear_secret: row.clearSecret || undefined,
    chat_id: row.chatId.trim() || undefined,
    use_proxy: row.useProxy,
    events: row.events,
  };
}

function extractUrlOrigin(raw: string): string {
  const s = (raw || '').trim();
  if (!s) return '';
  try {
    return new URL(s).origin.toLowerCase();
  } catch {
    return '';
  }
}

export function WebhookAlertsPanel() {
  const {t} = useI18n();
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [deliveriesBusy, setDeliveriesBusy] = useState(false);
  const [enabled, setEnabled] = useState(false);
  const [cooldownMin, setCooldownMin] = useState('30');
  const [lowCreditThr, setLowCreditThr] = useState('100');
  const [expWarnDays, setExpWarnDays] = useState('3');
  const [events, setEvents] = useState<Record<WebhookEventType, boolean>>(DEFAULT_EVENTS);
  const [targets, setTargets] = useState<TargetRow[]>([]);
  const [allowPrivateEnv, setAllowPrivateEnv] = useState(false);
  const [deliveries, setDeliveries] = useState<WebhookDelivery[]>([]);
  const [testingIds, setTestingIds] = useState<Set<string>>(() => new Set());
  const [testResults, setTestResults] = useState<Record<string, WebhookDelivery>>({});

  const applyServerConfig = useCallback((cfg: WebhookConfigResponse) => {
    setEnabled(Boolean(cfg.enabled));
    setCooldownMin(String(cfg.cooldown_minutes ?? 30));
    setLowCreditThr(String(cfg.low_credit_threshold ?? 100));
    setExpWarnDays(String(cfg.expiring_warn_days ?? 3));
    setEvents({...DEFAULT_EVENTS, ...(cfg.events || {})});
    setTargets((cfg.targets || []).map(toTargetRow));
    setAllowPrivateEnv(Boolean(cfg.allow_private_env));
    setDeliveries(Array.isArray(cfg.deliveries) ? cfg.deliveries : []);
  }, []);

  const loadConfig = useCallback(async () => {
    setLoading(true);
    try {
      const cfg = await webhookApi.config();
      applyServerConfig(cfg);
    } catch (e) {
      notify.err(translateBackendMessage(errText(e)));
    } finally {
      setLoading(false);
    }
  }, [applyServerConfig]);

  const refreshDeliveries = useCallback(async () => {
    setDeliveriesBusy(true);
    try {
      const cfg = await webhookApi.config();
      setDeliveries(Array.isArray(cfg.deliveries) ? cfg.deliveries : []);
    } catch (e) {
      notify.err(translateBackendMessage(errText(e)));
    } finally {
      setDeliveriesBusy(false);
    }
  }, []);

  useEffect(() => {
    void loadConfig();
  }, [loadConfig]);

  function addTarget() {
    const localId = `new-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`;
    setTargets((prev) => [
      ...prev,
      {
        localId,
        name: '',
        type: 'feishu',
        enabled: true,
        url: '',
        urlMasked: '',
        urlConfigured: false,
        secret: '',
        secretSet: false,
        clearSecret: false,
        chatId: '',
        useProxy: false,
        events: [],
      },
    ]);
  }

  function updateTarget(localId: string, patch: Partial<TargetRow>) {
    setTargets((prev) => prev.map((r) => (r.localId === localId ? {...r, ...patch} : r)));
  }

  function removeTarget(localId: string) {
    setTargets((prev) => prev.filter((r) => r.localId !== localId));
  }

  async function handleSave() {
    setSaving(true);
    try {
      const saved = await webhookApi.save({
        enabled,
        cooldown_minutes: Math.max(1, Math.min(1440, parseInt(cooldownMin, 10) || 30)),
        low_credit_threshold: Math.max(0, parseInt(lowCreditThr, 10) || 0),
        expiring_warn_days: Math.max(1, Math.min(90, parseInt(expWarnDays, 10) || 3)),
        events,
        targets: targets.map(toPayload),
      });
      applyServerConfig(saved);
      notify.ok(t('settings.webhookSaved'));
    } catch (e) {
      notify.err(translateBackendMessage(errText(e)));
    } finally {
      setSaving(false);
    }
  }

  async function handleTest(row: TargetRow) {
    setTestingIds((prev) => {
      const next = new Set(prev);
      next.add(row.localId);
      return next;
    });
    try {
      const res = await webhookApi.test({target: toPayload(row)});
      setTestResults((prev) => ({...prev, [row.localId]: res}));
      if (res.ok) {
        notify.ok(t('settings.webhookTestOk', {ms: res.ms}));
      } else {
        notify.warn(
          t('settings.webhookTestFail'),
          res.error ? translateBackendMessage(res.error) : `HTTP ${res.status}`,
        );
      }
      const latest = await webhookApi.config().catch(() => null);
      if (latest) setDeliveries(latest.deliveries || []);
    } catch (e) {
      notify.err(translateBackendMessage(errText(e)));
    } finally {
      setTestingIds((prev) => {
        const next = new Set(prev);
        next.delete(row.localId);
        return next;
      });
    }
  }

  if (loading) {
    return (
      <div className="flex items-center justify-center rounded-[20px] bg-muted p-10 text-xs text-muted-foreground">
        <Loader2 className="mr-2 h-4 w-4 animate-spin" />
        {t('common.loading')}
      </div>
    );
  }

  return (
    <div className="space-y-4">
      {/* 1. 全局开关与阈值 */}
      <section className="space-y-4 rounded-[20px] bg-muted p-5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h2 className="flex items-center gap-2 text-sm font-medium">
              <Bell className="h-4 w-4" />
              {t('settings.webhookTitle')}
            </h2>
            <p className="text-xs text-muted-foreground">{t('settings.webhookDesc')}</p>
          </div>
          <div className="flex items-center gap-3">
            <div className="flex items-center gap-2">
              <Label className="text-xs text-muted-foreground">{t('settings.webhookEnableLabel')}</Label>
              <Switch checked={enabled} onCheckedChange={setEnabled} />
            </div>
            <Button size="sm" className="rounded-full" disabled={saving} onClick={() => void handleSave()}>
              {saving ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Save className="h-3.5 w-3.5" />}
              {t('settings.webhookSave')}
            </Button>
          </div>
        </div>

        <div className="grid gap-3 sm:grid-cols-3">
          <div className="space-y-1">
            <Label className="text-xs text-muted-foreground">{t('settings.webhookCooldownLabel')}</Label>
            <Input
              type="number"
              min={1}
              max={1440}
              value={cooldownMin}
              onChange={(e) => setCooldownMin(e.target.value)}
              className="h-8 bg-background font-mono text-xs"
            />
          </div>
          <div className="space-y-1">
            <Label className="text-xs text-muted-foreground">{t('settings.webhookLowCreditLabel')}</Label>
            <Input
              type="number"
              min={0}
              value={lowCreditThr}
              onChange={(e) => setLowCreditThr(e.target.value)}
              className="h-8 bg-background font-mono text-xs"
            />
          </div>
          <div className="space-y-1">
            <Label className="text-xs text-muted-foreground">{t('settings.webhookExpDaysLabel')}</Label>
            <Input
              type="number"
              min={1}
              max={90}
              value={expWarnDays}
              onChange={(e) => setExpWarnDays(e.target.value)}
              className="h-8 bg-background font-mono text-xs"
            />
          </div>
        </div>

        {/* 订阅事件矩阵 */}
        <div className="space-y-2 pt-1">
          <div className="text-xs font-medium">{t('settings.webhookEventsTitle')}</div>
          <div className="grid gap-2 sm:grid-cols-2 lg:grid-cols-3">
            {EVENT_ITEMS.map((ev) => (
              <div
                key={ev.key}
                className="flex items-start justify-between gap-2 rounded-xl bg-background/70 px-3 py-2.5"
              >
                <div className="min-w-0">
                  <div className="text-xs font-medium">{t(ev.labelKey)}</div>
                  <div className="text-[11px] text-muted-foreground">{t(ev.descKey)}</div>
                </div>
                <Switch
                  checked={Boolean(events[ev.key])}
                  onCheckedChange={(v) => setEvents((prev) => ({...prev, [ev.key]: v}))}
                />
              </div>
            ))}
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-2 text-[11px] text-muted-foreground">
          <ShieldAlert className="h-3.5 w-3.5 shrink-0 text-amber-500" />
          <span>{t('settings.webhookSsrfNote')}</span>
          {allowPrivateEnv && (
            <Badge variant="outline" className="rounded-full text-[10px] text-amber-500">
              QD_WEBHOOK_ALLOW_PRIVATE=1
            </Badge>
          )}
        </div>
      </section>

      {/* 2. 告警通道列表 */}
      <section className="space-y-3 rounded-[20px] bg-muted p-5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h3 className="text-sm font-medium">{t('settings.webhookTargetsTitle')}</h3>
            <p className="text-xs text-muted-foreground">{t('settings.webhookTargetsDesc')}</p>
          </div>
          <Button size="sm" variant="outline" className="rounded-full" onClick={addTarget}>
            <Plus className="h-3.5 w-3.5" />
            {t('settings.webhookAddTarget')}
          </Button>
        </div>

        {targets.length === 0 ? (
          <div className="rounded-xl border border-dashed border-border bg-background/40 px-4 py-8 text-center text-xs text-muted-foreground">
            {t('settings.webhookEmptyTargets')}
          </div>
        ) : (
          <div className="space-y-3">
            {targets.map((row) => {
              const meta = CHANNEL_OPTIONS.find((c) => c.value === row.type) || CHANNEL_OPTIONS[0];
              const lastTest = testResults[row.localId];
              const isTesting = testingIds.has(row.localId);
              const origOrigin = extractUrlOrigin(row.urlMasked);
              const draftOrigin = extractUrlOrigin(row.url);
              const originChanged = Boolean(
                row.url.trim() && origOrigin && draftOrigin && origOrigin !== draftOrigin,
              );
              const secretRetained = row.secretSet && !row.clearSecret && !originChanged;
              return (
                <div key={row.localId} className="space-y-3 rounded-2xl border border-border/60 bg-background/80 p-4">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex flex-wrap items-center gap-2">
                      <Select
                        value={row.type}
                        onValueChange={(v) => updateTarget(row.localId, {type: v as WebhookChannelType})}
                      >
                        <SelectTrigger className="h-8 w-36 bg-background text-xs">
                          <SelectValue />
                        </SelectTrigger>
                        <SelectContent>
                          {CHANNEL_OPTIONS.map((opt) => (
                            <SelectItem key={opt.value} value={opt.value}>
                              {t(opt.labelKey)}
                            </SelectItem>
                          ))}
                        </SelectContent>
                      </Select>

                      <Input
                        value={row.name}
                        onChange={(e) => updateTarget(row.localId, {name: e.target.value})}
                        placeholder={t('settings.webhookNamePlaceholder')}
                        className="h-8 w-44 bg-background text-xs"
                      />
                    </div>

                    <div className="flex items-center gap-2">
                      <Switch
                        checked={row.enabled}
                        onCheckedChange={(v) => updateTarget(row.localId, {enabled: v})}
                      />
                      <Button
                        size="sm"
                        variant="outline"
                        className="h-7 rounded-full px-2.5 text-xs"
                        disabled={isTesting}
                        onClick={() => void handleTest(row)}
                      >
                        {isTesting ? (
                          <Loader2 className="h-3 w-3 animate-spin" />
                        ) : (
                          <Send className="h-3 w-3" />
                        )}
                        {t('settings.webhookTestBtn')}
                      </Button>
                      <ConfirmDialog
                        title={t('accounts.delete')}
                        description={row.name.trim() || row.urlMasked || t(meta.labelKey)}
                        destructive
                        onConfirm={() => removeTarget(row.localId)}
                        trigger={
                          <Button
                            size="sm"
                            variant="ghost"
                            className="h-7 rounded-full px-2 text-red-500 hover:text-red-500"
                          >
                            <Trash2 className="h-3.5 w-3.5" />
                          </Button>
                        }
                      />
                    </div>
                  </div>

                  <div className="grid gap-2.5 sm:grid-cols-2">
                    <div className="space-y-1 sm:col-span-2">
                      <div className="flex items-center justify-between text-[11px] text-muted-foreground">
                        <span>Webhook URL</span>
                        {row.urlConfigured && !row.url && (
                          <span className="font-mono text-[10px]">{row.urlMasked}</span>
                        )}
                      </div>
                      <Input
                        value={row.url}
                        onChange={(e) => updateTarget(row.localId, {url: e.target.value})}
                        placeholder={
                          row.urlConfigured
                            ? t('settings.webhookUrlKeepPlaceholder', {masked: row.urlMasked})
                            : meta.placeholder
                        }
                        className="h-8 bg-background font-mono text-xs"
                      />
                    </div>

                    {row.type === 'telegram' && (
                      <div className="space-y-1">
                        <Label className="text-[11px] text-muted-foreground">Telegram Chat ID</Label>
                        <Input
                          value={row.chatId}
                          onChange={(e) => updateTarget(row.localId, {chatId: e.target.value})}
                          placeholder="-1001234567890"
                          className="h-8 bg-background font-mono text-xs"
                        />
                      </div>
                    )}

                    {meta.supportsSecret && (
                      <div className="space-y-1">
                        <div className="flex items-center justify-between">
                          <Label className="text-[11px] text-muted-foreground">
                            {t('settings.webhookSecretLabel')}
                          </Label>
                          {secretRetained && (
                            <button
                              type="button"
                              className="text-[10px] text-amber-500 hover:underline"
                              onClick={() => updateTarget(row.localId, {clearSecret: true, secret: ''})}
                            >
                              {t('settings.webhookClearSecret')}
                            </button>
                          )}
                        </div>
                        <Input
                          type="password"
                          value={row.secret}
                          onChange={(e) => updateTarget(row.localId, {secret: e.target.value, clearSecret: false})}
                          placeholder={
                            secretRetained
                              ? t('settings.webhookSecretKeepPlaceholder')
                              : t('settings.webhookSecretPlaceholder')
                          }
                          className="h-8 bg-background font-mono text-xs"
                        />
                      </div>
                    )}

                    <div className="flex items-center justify-between rounded-xl bg-muted/60 px-3 py-1.5">
                      <span className="text-[11px] text-muted-foreground">{t('settings.webhookUseProxyLabel')}</span>
                      <Switch
                        checked={row.useProxy}
                        onCheckedChange={(v) => updateTarget(row.localId, {useProxy: v})}
                      />
                    </div>
                  </div>

                  {lastTest && (
                    <div
                      className={
                        lastTest.ok
                          ? 'flex items-center gap-1.5 rounded-xl bg-emerald-500/10 px-3 py-1.5 text-[11px] text-emerald-500'
                          : 'flex items-center gap-1.5 rounded-xl bg-red-500/10 px-3 py-1.5 text-[11px] text-red-500'
                      }
                    >
                      {lastTest.ok ? <CheckCircle2 className="h-3.5 w-3.5" /> : <XCircle className="h-3.5 w-3.5" />}
                      <span>
                        {lastTest.ok
                          ? t('settings.webhookTestOk', {ms: lastTest.ms})
                          : `${lastTest.error ? translateBackendMessage(lastTest.error) : `HTTP ${lastTest.status}`} (${lastTest.ms} ms)`}
                      </span>
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        )}
      </section>

      {/* 3. 最近投递记录 */}
      <section className="space-y-3 rounded-[20px] bg-muted p-5">
        <div className="flex items-center justify-between gap-2">
          <h3 className="text-sm font-medium">{t('settings.webhookDeliveriesTitle')}</h3>
          <Button
            size="sm"
            variant="ghost"
            className="h-7 rounded-full text-xs"
            disabled={deliveriesBusy}
            onClick={() => void refreshDeliveries()}
          >
            <RefreshCw className={`h-3 w-3 ${deliveriesBusy ? 'animate-spin' : ''}`} />
            {t('common.refresh')}
          </Button>
        </div>

        {deliveries.length === 0 ? (
          <div className="rounded-xl bg-background/50 px-4 py-5 text-center text-xs text-muted-foreground">
            {t('settings.webhookDeliveriesEmpty')}
          </div>
        ) : (
          <div className="max-h-64 overflow-y-auto rounded-xl bg-background/70">
            <div className="divide-y divide-border/50 text-xs">
              {deliveries.slice(0, 20).map((d, idx) => (
                <div key={`${d.at}-${d.target_id}-${idx}`} className="flex flex-wrap items-center justify-between gap-2 px-3 py-2">
                  <div className="flex min-w-0 items-center gap-2">
                    {d.ok ? (
                      <CheckCircle2 className="h-3.5 w-3.5 shrink-0 text-emerald-500" />
                    ) : (
                      <XCircle className="h-3.5 w-3.5 shrink-0 text-red-500" />
                    )}
                    <Badge variant="outline" className="rounded-full text-[10px]">
                      {d.target_name || d.target_type}
                    </Badge>
                    <span className="truncate font-medium">{d.title || d.event}</span>
                    {!d.ok && d.error && (
                      <span className="truncate font-mono text-[11px] text-red-500">
                        {translateBackendMessage(d.error)}
                      </span>
                    )}
                  </div>
                  <div className="flex shrink-0 items-center gap-2 font-mono text-[11px] text-muted-foreground">
                    <span>{d.status ? `HTTP ${d.status}` : 'ERR'}</span>
                    <span>{d.ms} ms</span>
                    <span>{d.iso}</span>
                  </div>
                </div>
              ))}
            </div>
          </div>
        )}
      </section>
    </div>
  );
}
