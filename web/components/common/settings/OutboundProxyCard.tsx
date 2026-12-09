'use client';

import {useEffect, useState} from 'react';
import {Activity, Globe, Loader2, Save} from 'lucide-react';
import {notify} from '@/lib/toast';
import {useI18n} from '@/lib/i18n/provider';
import {RichText} from '@/lib/i18n/rich-text';
import {translateBackendMessage} from '@/lib/i18n/tasklog';
import {proxyApi, errText} from '@/lib/api';
import type {OutboundProxyMode, ProxyProbe, ProxySettings} from '@/lib/types';
import {Badge} from '@/components/ui/badge';
import {Button} from '@/components/ui/button';
import {Input} from '@/components/ui/input';
import {Label} from '@/components/ui/label';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';

export interface OutboundProxyCardProps {
  proxyCfg: ProxySettings | undefined;
  isInitialLoading: boolean;
  onSaved: () => Promise<unknown> | void;
}

/** 出站代理配置与在线连通性探测卡片 */
export function OutboundProxyCard({proxyCfg, isInitialLoading, onSaved}: OutboundProxyCardProps) {
  const {t} = useI18n();
  const [proxyMode, setProxyMode] = useState<OutboundProxyMode>('env');
  const [proxyUrl, setProxyUrl] = useState('');
  const [proxySaving, setProxySaving] = useState(false);
  const [proxyProbing, setProxyProbing] = useState(false);
  const [proxyProbeRes, setProxyProbeRes] = useState<ProxyProbe | null>(null);

  useEffect(() => {
    if (!proxyCfg) return;
    const m = proxyCfg.mode;
    setProxyMode(m === 'direct' || m === 'system' || m === 'custom' || m === 'env' ? m : 'env');
    setProxyUrl(proxyCfg.url ?? '');
  }, [proxyCfg]);

  async function saveProxySettings() {
    if (proxyMode === 'custom' && !proxyUrl.trim()) {
      notify.warn(t('settings.outboundProxyUrlWarnSave'));
      return;
    }
    setProxySaving(true);
    setProxyProbeRes(null);
    try {
      const saved = await proxyApi.saveSettings({
        mode: proxyMode,
        url: proxyUrl.trim(),
      });
      notify.ok(
        saved.effective
          ? t('settings.outboundProxySavedEffective', {url: saved.effective})
          : t('settings.outboundProxySavedDirect'),
      );
      await onSaved();
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setProxySaving(false);
    }
  }

  async function probeProxySettings() {
    if (proxyMode === 'custom' && !proxyUrl.trim()) {
      notify.warn(t('settings.outboundProxyUrlWarnProbe'));
      return;
    }
    setProxyProbing(true);
    setProxyProbeRes(null);
    try {
      const res = await proxyApi.probeGlobal({
        mode: proxyMode,
        url: proxyUrl.trim(),
      });
      setProxyProbeRes(res);
      if (res.ok) {
        notify.ok(t('settings.outboundProxyProbeToastOk', {ms: res.ms}));
      } else {
        notify.warn(
          t('settings.outboundProxyProbeToastFail'),
          res.error ? translateBackendMessage(res.error) : t('settings.outboundProxyProbeToastFailHint'),
        );
      }
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setProxyProbing(false);
    }
  }

  return (
    <section className="space-y-4 rounded-[20px] bg-muted p-5">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <div className="flex flex-wrap items-center gap-2">
            <h2 className="flex items-center gap-1.5 text-sm font-medium">
              <Globe className="h-4 w-4" />
              {t('settings.outboundProxyTitle')}
            </h2>
            {proxyCfg && (
              <Badge
                variant="secondary"
                className={
                  proxyCfg.effective
                    ? 'rounded-full bg-emerald-500/15 font-mono text-[11px] text-emerald-400'
                    : 'rounded-full text-[11px] text-muted-foreground'
                }
              >
                {proxyCfg.effective
                  ? t('settings.outboundProxyActive', {url: proxyCfg.effective})
                  : t('settings.outboundProxyDirect')}
              </Badge>
            )}
          </div>
          <p className="text-xs text-muted-foreground">
            {t('settings.outboundProxyDesc')}
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <Button
            size="sm"
            variant="outline"
            className="rounded-full"
            disabled={proxyProbing || isInitialLoading}
            onClick={() => void probeProxySettings()}
          >
            {proxyProbing ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Activity className="h-3.5 w-3.5" />}
            {t('settings.outboundProxyTestBtn')}
          </Button>
          <Button
            size="sm"
            className="rounded-full"
            disabled={proxySaving || isInitialLoading}
            onClick={() => void saveProxySettings()}
          >
            {proxySaving ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Save className="h-3.5 w-3.5" />}
            {t('settings.outboundProxySaveBtn')}
          </Button>
        </div>
      </div>

      <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
        <div className="space-y-1.5">
          <Label className="text-xs text-muted-foreground">{t('settings.outboundProxyModeLabel')}</Label>
          <Select
            value={proxyMode}
            onValueChange={(v) => {
              setProxyMode(v as OutboundProxyMode);
              setProxyProbeRes(null);
            }}
          >
            <SelectTrigger className="bg-background"><SelectValue /></SelectTrigger>
            <SelectContent>
              <SelectItem value="direct">{t('settings.outboundProxyModeDirect')}</SelectItem>
              <SelectItem value="system">{t('settings.outboundProxyModeSystem')}</SelectItem>
              <SelectItem value="custom">{t('settings.outboundProxyModeCustom')}</SelectItem>
              <SelectItem value="env">{t('settings.outboundProxyModeEnv')}</SelectItem>
            </SelectContent>
          </Select>
        </div>

        {proxyMode === 'custom' ? (
          <div className="space-y-1.5">
            <div className="flex items-center justify-between gap-2">
              <Label className="text-xs text-muted-foreground">{t('settings.outboundProxyUrlLabel')}</Label>
              {proxyCfg?.system_proxy_detected && proxyUrl.trim() !== proxyCfg.system_proxy_detected && (
                <button
                  type="button"
                  className="text-[11px] text-blue-400 hover:underline"
                  onClick={() => setProxyUrl(proxyCfg.system_proxy_detected || '')}
                >
                  {t('settings.outboundProxyFillSystem', {url: proxyCfg.system_proxy_detected})}
                </button>
              )}
            </div>
            <Input
              value={proxyUrl}
              onChange={(e) => setProxyUrl(e.target.value)}
              placeholder={t('settings.outboundProxyUrlPlaceholder')}
              className="bg-background font-mono text-xs"
            />
          </div>
        ) : (
          <div className="flex flex-col justify-center rounded-xl bg-background/60 px-3.5 py-2.5 text-xs">
            {proxyMode === 'system' ? (
              proxyCfg?.system_proxy_detected ? (
                <div className="text-emerald-400">
                  {t('settings.outboundProxySystemDetected')}
                  <span className="font-mono">{proxyCfg.system_proxy_detected}</span>
                </div>
              ) : (
                <div className="text-amber-400">
                  {t('settings.outboundProxySystemNone')}
                </div>
              )
            ) : proxyMode === 'direct' ? (
              <div className="text-muted-foreground">
                {t('settings.outboundProxyDirectHint')}
              </div>
            ) : (
              <div className="text-muted-foreground">
                {proxyCfg?.env_http_proxy
                  ? <>{t('settings.outboundProxyEnvDetected')}<span className="font-mono text-foreground">{proxyCfg.env_http_proxy}</span></>
                  : t('settings.outboundProxyEnvNone')}
              </div>
            )}
          </div>
        )}
      </div>

      {proxyProbeRes && (
        <div
          className={
            proxyProbeRes.ok
              ? 'rounded-xl bg-emerald-500/10 px-3.5 py-2.5 text-xs text-emerald-400'
              : 'rounded-xl bg-red-500/10 px-3.5 py-2.5 text-xs text-red-400'
          }
        >
          {proxyProbeRes.ok ? (
            <>
              {t('settings.outboundProxyProbeOkLabel')} · <span className="font-mono">{proxyProbeRes.ms} ms</span> ·{' '}
              {proxyProbeRes.effective
                ? t('settings.outboundProxyProbeVia', {url: proxyProbeRes.effective})
                : t('settings.outboundProxyProbeDirect')}{' '}
              → <span className="font-mono">{proxyProbeRes.target}</span>
              {proxyProbeRes.status ? ` (HTTP ${proxyProbeRes.status})` : ''}
            </>
          ) : (
            <>
              {t('settings.outboundProxyProbeFailLabel')} (<span className="font-mono">{proxyProbeRes.ms} ms</span>):{' '}
              {proxyProbeRes.error
                ? translateBackendMessage(proxyProbeRes.error)
                : t('settings.outboundProxyProbeFailFallback')}
            </>
          )}
        </div>
      )}

      <p className="text-[11px] text-muted-foreground">
        <RichText text={t('settings.outboundProxyProtocolNote')} />
      </p>
    </section>
  );
}
