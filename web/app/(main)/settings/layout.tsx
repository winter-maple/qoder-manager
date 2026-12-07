'use client';

import {useEffect, useState} from 'react';
import {
  Activity,
  FileText,
  Globe,
  Info,
  KeyRound,
  Loader2,
  Power,
  RefreshCw,
  Save,
  Server,
  Settings as SettingsIcon,
  ShieldCheck,
  Shuffle,
  Stethoscope,
} from 'lucide-react';
import {usePathname} from 'next/navigation';
import {notify} from '@/lib/toast';
import {useI18n} from '@/lib/i18n/provider';
import {RichText} from '@/lib/i18n/rich-text';
import {translateBackendMessage} from '@/lib/i18n/tasklog';
import {proxyApi, qoderApi, systemApi, errText} from '@/lib/api';
import type {OutboundProxyMode, ProxyProbe} from '@/lib/types';
import {useAsyncAll} from '@/lib/use-async-data';
import {
  DEFAULT_SETTINGS_TAB,
  SETTINGS_TABS,
  SETTINGS_TAB_LABEL_KEYS,
  settingsTabFromPath,
  settingsTabHref,
  type SettingsTab,
} from '@/lib/settings-tabs';
import {PageHeader} from '@/components/common/layout/PageHeader';
import {SectionTabs, type SectionTabItem} from '@/components/common/layout/SectionTabs';
import {LoadError} from '@/components/common/states/LoadError';
import {ConfirmDialog} from '@/components/common/layout/ConfirmDialog';
import {PricingPanel} from '@/components/common/settings/PricingPanel';
import {ChangelogPanel} from '@/components/common/settings/ChangelogPanel';
import {Button} from '@/components/ui/button';
import {Badge} from '@/components/ui/badge';
import {Input} from '@/components/ui/input';
import {Label} from '@/components/ui/label';
import {Switch} from '@/components/ui/switch';
import {Textarea} from '@/components/ui/textarea';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import {Tabs, TabsContent} from '@/components/ui/tabs';

const TAB_ICONS: Record<SettingsTab, React.ReactNode> = {
  upstream: <Server className="h-3.5 w-3.5" />,
  models: <Shuffle className="h-3.5 w-3.5" />,
  system: <SettingsIcon className="h-3.5 w-3.5" />,
  changelog: <FileText className="h-3.5 w-3.5" />,
  about: <Info className="h-3.5 w-3.5" />,
};

export default function SettingsLayout({children}: {children: React.ReactNode}) {
  const pathname = usePathname();
  const {t} = useI18n();
  const activeTab: SettingsTab = settingsTabFromPath(pathname) ?? DEFAULT_SETTINGS_TAB;

  const {values, isInitialLoading, isInitialFailed, reload} = useAsyncAll({
    qoder: () => qoderApi.settings(),
    proxy: () => proxyApi.settings(),
    update: () => systemApi.checkUpdate(false),
  }, []);

  const cfg = (values.qoder ?? {}) as Record<string, unknown>;
  const proxyCfg = values.proxy;
  const [freshUpdate, setFreshUpdate] = useState<typeof values.update | null>(null);
  const [checkingUpdate, setCheckingUpdate] = useState(false);
  const updateInfo = freshUpdate ?? values.update;

  // Editable form state synced from server
  const [realm, setRealm] = useState('cn');
  const [omitSysPrompt, setOmitSysPrompt] = useState(false);
  const [identityGuard, setIdentityGuard] = useState(false);
  const [webTools, setWebTools] = useState(false);
  const [toolEchoMode, setToolEchoMode] = useState('__default__');
  const [anthropicThinking, setAnthropicThinking] = useState('__default__');
  const [teamMaxConcurrency, setTeamMaxConcurrency] = useState('');
  const [bannedModels, setBannedModels] = useState('');
  const [saving, setSaving] = useState(false);

  // Outbound proxy form state
  const [proxyMode, setProxyMode] = useState<OutboundProxyMode>('env');
  const [proxyUrl, setProxyUrl] = useState('');
  const [proxySaving, setProxySaving] = useState(false);
  const [proxyProbing, setProxyProbing] = useState(false);
  const [proxyProbeRes, setProxyProbeRes] = useState<ProxyProbe | null>(null);

  const identityGuardEnv = String(cfg.identity_guard_env || '').trim();
  const webToolsEnv = String(cfg.web_tools_enabled_env || '').trim();
  const toolEchoModeEnv = String(cfg.tool_echo_mode_env || '').trim();
  const anthropicThinkingEnv = String(cfg.anthropic_thinking_env || '').trim();
  const teamMaxConcurrencyEnv = String(cfg.team_max_concurrency_env || '').trim();
  const effectiveTeamConcurrency = Number(cfg.team_max_concurrency || 1);

  // Password change state
  const [curPwd, setCurPwd] = useState('');
  const [newPwd, setNewPwd] = useState('');
  const [pwdBusy, setPwdBusy] = useState(false);

  // Queue diag state
  const [diagModel, setDiagModel] = useState('auto');
  const [diagBusy, setDiagBusy] = useState(false);
  const [diagRes, setDiagRes] = useState<Record<string, unknown> | null>(null);

  useEffect(() => {
    const raw = values.qoder as Record<string, unknown> | undefined;
    if (!raw) return;
    setRealm(String(raw.current_realm || 'cn'));
    setOmitSysPrompt(Boolean(raw.omit_default_system_prompt));
    setIdentityGuard(Boolean(raw.identity_guard));
    setWebTools(Boolean(raw.web_tools));
    const teSetting = String(raw.tool_echo_mode_setting ?? '').trim().toLowerCase();
    setToolEchoMode(teSetting === 'strict' || teSetting === 'lenient' ? teSetting : '__default__');
    const atSetting = String(raw.anthropic_thinking_setting ?? '').trim().toLowerCase();
    setAnthropicThinking(atSetting === 'empty' || atSetting === 'off' ? atSetting : '__default__');
    const concSetting = raw.team_max_concurrency_setting;
    setTeamMaxConcurrency(
      typeof concSetting === 'number' && Number.isFinite(concSetting) && concSetting >= 1
        ? String(Math.trunc(concSetting))
        : '',
    );
    const bm = raw.banned_models;
    setBannedModels(Array.isArray(bm) ? bm.join('\n') : String(bm || ''));
  }, [values.qoder]);

  useEffect(() => {
    if (!values.proxy) return;
    const m = values.proxy.mode;
    setProxyMode(m === 'direct' || m === 'system' || m === 'custom' || m === 'env' ? m : 'env');
    setProxyUrl(values.proxy.url ?? '');
  }, [values.proxy]);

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
      await reload();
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

  async function saveGatewaySettings() {
    let concPayload: number | undefined;
    if (!teamMaxConcurrencyEnv) {
      const concRaw = teamMaxConcurrency.trim();
      concPayload = 0;
      if (concRaw !== '') {
        if (!/^\d+$/.test(concRaw)) {
          notify.warn(t('settings.teamConcurrencyInvalidInt'));
          return;
        }
        const parsed = Number(concRaw);
        if (parsed < 1 || parsed > 16) {
          notify.warn(t('settings.teamConcurrencyInvalidRange'));
          return;
        }
        concPayload = parsed;
      }
    }
    setSaving(true);
    try {
      const payload: Record<string, unknown> = {
        realm,
        omit_default_system_prompt: omitSysPrompt,
      };
      if (concPayload !== undefined) payload.team_max_concurrency = concPayload;
      if (!identityGuardEnv) payload.identity_guard = identityGuard;
      if (!webToolsEnv) payload.web_tools = webTools;
      if (!toolEchoModeEnv) {
        payload.tool_echo_mode = toolEchoMode === '__default__' ? '' : toolEchoMode;
      }
      if (!anthropicThinkingEnv) {
        payload.anthropic_thinking = anthropicThinking === '__default__' ? '' : anthropicThinking;
      }
      await qoderApi.saveSettings(payload);
      notify.ok(t('settings.gatewaySaved'));
      await reload();
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setSaving(false);
    }
  }

  async function saveBannedModels() {
    setSaving(true);
    try {
      await qoderApi.saveSettings({
        banned_models: bannedModels
          .split(/[\n,;]+/)
          .map((s) => s.trim())
          .filter(Boolean),
      });
      notify.ok(t('settings.gatewaySaved'));
      await reload();
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setSaving(false);
    }
  }

  async function handleChangePassword(e: React.FormEvent) {
    e.preventDefault();
    if (!curPwd || !newPwd) return;
    setPwdBusy(true);
    try {
      await qoderApi.changePassword(curPwd, newPwd);
      setCurPwd('');
      setNewPwd('');
      notify.ok(t('settings.pwdChanged'));
    } catch (err) {
      notify.err(errText(err));
    } finally {
      setPwdBusy(false);
    }
  }

  async function runQueueDiag() {
    setDiagBusy(true);
    setDiagRes(null);
    try {
      const r = await qoderApi.diagQueue({
        model: diagModel.trim() || 'auto',
        realm: realm === 'intl' ? 'global' : 'cn',
      });
      setDiagRes(r);
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setDiagBusy(false);
    }
  }

  async function handleCheckUpdate() {
    setCheckingUpdate(true);
    try {
      const res = await systemApi.checkUpdate(true);
      setFreshUpdate(res);
      if (res.manager?.error) {
        notify.warn(t('settings.checkUpdateFailed'), translateBackendMessage(res.manager.error));
      } else if (res.manager?.has_update) {
        notify.ok(
          t('settings.checkUpdateFound', {latest: res.manager.latest ?? ''}),
          t('settings.checkUpdateCurrent', {current: res.manager.current ?? ''}),
        );
      } else {
        notify.ok(t('settings.checkUpdateUpToDate'), `v${res.manager?.current || cfg.version || ''}`);
      }
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setCheckingUpdate(false);
    }
  }

  const navItems: SectionTabItem[] = SETTINGS_TABS.map((tab) => ({
    href: settingsTabHref(tab),
    label: t(SETTINGS_TAB_LABEL_KEYS[tab]),
    icon: TAB_ICONS[tab],
  }));

  const shutdownInfo = (cfg.shutdown ?? {}) as Record<string, unknown>;
  const canShutdown = Boolean(shutdownInfo.can_shutdown);

  return (
    <div className="flex flex-col gap-4 md:gap-6">
      <PageHeader
        title={t('nav.settings')}
        description={t('settings.qoderDesc')}
      />

      <SectionTabs items={navItems} active={settingsTabHref(activeTab)} />

      {isInitialFailed && <LoadError variant="page" onRetry={reload} />}

      {!isInitialFailed && (
        <Tabs value={activeTab} className="space-y-4">
          {/* 1. 网关配置 */}
          <TabsContent value="upstream" className="space-y-4">
            <section className="space-y-5 rounded-[20px] bg-muted p-5">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div>
                  <h2 className="text-sm font-medium">{t('settings.corePolicyTitle')}</h2>
                  <p className="text-xs text-muted-foreground">{t('settings.corePolicyDesc')}</p>
                </div>
                <Button size="sm" className="rounded-full" disabled={saving || isInitialLoading} onClick={() => void saveGatewaySettings()}>
                  {saving ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Save className="h-3.5 w-3.5" />}
                  {t('settings.saveConfig')}
                </Button>
              </div>

              <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
                <div className="space-y-1.5">
                  <Label className="text-xs text-muted-foreground">{t('settings.defaultRealm')}</Label>
                  <Select value={realm} onValueChange={setRealm}>
                    <SelectTrigger className="bg-background"><SelectValue /></SelectTrigger>
                    <SelectContent>
                      <SelectItem value="cn">{t('settings.realmCnOption')}</SelectItem>
                      <SelectItem value="intl">{t('settings.realmIntlOption')}</SelectItem>
                    </SelectContent>
                  </Select>
                </div>

                <div className="space-y-1.5">
                  <Label className="text-xs text-muted-foreground">
                    {t('settings.anthropicThinkingLabel')}
                    {anthropicThinkingEnv && (
                      <span className="ml-1.5 text-[10px] text-amber-500">
                        {t('settings.envLockedVar', {name: 'QD_ANTHROPIC_THINKING', value: anthropicThinkingEnv})}
                      </span>
                    )}
                  </Label>
                  <Select value={anthropicThinking} onValueChange={setAnthropicThinking} disabled={Boolean(anthropicThinkingEnv)}>
                    <SelectTrigger className="bg-background"><SelectValue /></SelectTrigger>
                    <SelectContent>
                      <SelectItem value="__default__">{t('settings.anthropicThinkingDefault')}</SelectItem>
                      <SelectItem value="empty">{t('settings.anthropicThinkingEmpty')}</SelectItem>
                      <SelectItem value="off">{t('settings.anthropicThinkingOff')}</SelectItem>
                    </SelectContent>
                  </Select>
                </div>

                <div className="space-y-1.5">
                  <Label className="text-xs text-muted-foreground">
                    {t('settings.toolEchoLabel')}
                    {toolEchoModeEnv && (
                      <span className="ml-1.5 text-[10px] text-amber-500">
                        {t('settings.envLockedVar', {name: 'QD_TOOL_ECHO_MODE', value: toolEchoModeEnv})}
                      </span>
                    )}
                  </Label>
                  <Select value={toolEchoMode} onValueChange={setToolEchoMode} disabled={Boolean(toolEchoModeEnv)}>
                    <SelectTrigger className="bg-background"><SelectValue /></SelectTrigger>
                    <SelectContent>
                      <SelectItem value="__default__">{t('settings.toolEchoDefault', {mode: String(cfg.tool_echo_mode || 'strict')})}</SelectItem>
                      <SelectItem value="strict">{t('settings.toolEchoStrict')}</SelectItem>
                      <SelectItem value="lenient">{t('settings.toolEchoLenient')}</SelectItem>
                    </SelectContent>
                  </Select>
                </div>

                <div className="space-y-1.5">
                  <Label className="text-xs text-muted-foreground">
                    {t('settings.teamConcurrencyLabel')}
                    <span className="ml-1.5 font-mono text-[10px] text-emerald-500">
                      {teamMaxConcurrencyEnv
                        ? t('settings.teamConcurrencyEffectiveEnv', {n: effectiveTeamConcurrency, env: teamMaxConcurrencyEnv})
                        : t('settings.teamConcurrencyEffective', {n: effectiveTeamConcurrency})}
                    </span>
                    {teamMaxConcurrencyEnv && (
                      <span className="ml-1.5 text-[10px] text-amber-500">{t('settings.envLockedShort')}</span>
                    )}
                  </Label>
                  <Input
                    type="number"
                    min={1}
                    max={16}
                    step={1}
                    disabled={Boolean(teamMaxConcurrencyEnv)}
                    value={teamMaxConcurrency}
                    onChange={(e) => setTeamMaxConcurrency(e.target.value)}
                    placeholder={t('settings.teamConcurrencyPlaceholder', {n: effectiveTeamConcurrency})}
                    className="bg-background font-mono"
                  />
                  <p className="text-[11px] text-muted-foreground">
                    {t('settings.teamConcurrencyHint')}
                  </p>
                </div>

                <div className="flex flex-col justify-center gap-3 rounded-xl bg-background/60 p-3 md:col-span-2">
                  <div className="flex items-center justify-between gap-2">
                    <div>
                      <div className="text-xs font-medium">
                        {t('settings.identityGuardTitle')}
                        {identityGuardEnv && (
                          <span className="ml-1.5 text-[10px] text-amber-500">{t('settings.envLockedShort')}</span>
                        )}
                      </div>
                      <div className="text-[11px] text-muted-foreground">{t('settings.identityGuardDesc')}</div>
                    </div>
                    <Switch checked={identityGuard} onCheckedChange={setIdentityGuard} disabled={Boolean(identityGuardEnv)} />
                  </div>
                  <div className="flex items-center justify-between gap-2">
                    <div>
                      <div className="text-xs font-medium">{t('settings.omitSysPromptTitle')}</div>
                      <div className="text-[11px] text-muted-foreground">{t('settings.omitSysPromptDesc')}</div>
                    </div>
                    <Switch checked={omitSysPrompt} onCheckedChange={setOmitSysPrompt} />
                  </div>
                  <div className="flex items-center justify-between gap-2">
                    <div>
                      <div className="text-xs font-medium">
                        {t('settings.webToolsTitle')}
                        {webToolsEnv && (
                          <span className="ml-1.5 text-[10px] text-amber-500">{t('settings.envLockedShort')}</span>
                        )}
                      </div>
                      <div className="text-[11px] text-muted-foreground">{t('settings.webToolsDesc')}</div>
                    </div>
                    <Switch checked={webTools} onCheckedChange={setWebTools} disabled={Boolean(webToolsEnv)} />
                  </div>
                </div>
              </div>
            </section>

            {/* 出站代理配置 */}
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

            <section className="space-y-3 rounded-[20px] bg-muted p-5">
              <div className="flex items-center gap-2 text-sm font-medium">
                <Stethoscope className="h-4 w-4" />
                {t('settings.queueDiagTitle')}
              </div>
              <p className="text-xs text-muted-foreground">
                {t('settings.queueDiagDesc')}
              </p>
              <div className="flex flex-wrap items-center gap-2">
                <Input
                  value={diagModel}
                  onChange={(e) => setDiagModel(e.target.value)}
                  placeholder={t('settings.queueDiagModelPlaceholder')}
                  className="h-8 max-w-xs bg-background font-mono text-xs"
                />
                <Button size="sm" variant="outline" className="rounded-full" disabled={diagBusy} onClick={() => void runQueueDiag()}>
                  {diagBusy ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Stethoscope className="h-3.5 w-3.5" />}
                  {t('settings.queueDiagRun')}
                </Button>
              </div>
              {diagRes && (
                <pre className="scroll-slim max-h-60 overflow-auto rounded-xl bg-background p-3 font-mono text-[11px]">
                  {JSON.stringify(diagRes, null, 2)}
                </pre>
              )}
            </section>
          </TabsContent>

          {/* 2. 模型封禁与参考价目 */}
          <TabsContent value="models" className="space-y-4">
            <section className="space-y-3 rounded-[20px] bg-muted p-5">
              <div className="flex items-center justify-between gap-2">
                <div>
                  <h2 className="text-sm font-medium">{t('settings.bannedModelsTitle')}</h2>
                  <p className="text-xs text-muted-foreground">{t('settings.bannedModelsDesc')}</p>
                </div>
                <Button size="sm" className="rounded-full" disabled={saving || isInitialLoading} onClick={() => void saveBannedModels()}>
                  {saving ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Save className="h-3.5 w-3.5" />}
                  {t('settings.bannedModelsSave')}
                </Button>
              </div>
              <Textarea
                value={bannedModels}
                onChange={(e) => setBannedModels(e.target.value)}
                rows={4}
                placeholder={t('settings.bannedModelsPlaceholder')}
                className="bg-background font-mono text-xs"
              />
            </section>

            <PricingPanel />
          </TabsContent>

          {/* 3. 系统、密码与版本检查 */}
          <TabsContent value="system" className="space-y-4">
            <section className="space-y-4 rounded-[20px] bg-muted p-5">
              <div className="flex items-center gap-2 text-sm font-medium">
                <KeyRound className="h-4 w-4" />
                {t('settings.changePwdTitle')}
              </div>
              <form onSubmit={handleChangePassword} className="grid max-w-md gap-3">
                <div className="space-y-1">
                  <Label className="text-xs text-muted-foreground">{t('settings.currentPwd')}</Label>
                  <Input type="password" autoComplete="current-password" value={curPwd} onChange={(e) => setCurPwd(e.target.value)} className="bg-background" />
                </div>
                <div className="space-y-1">
                  <Label className="text-xs text-muted-foreground">{t('settings.newPwd')}</Label>
                  <Input type="password" autoComplete="new-password" value={newPwd} onChange={(e) => setNewPwd(e.target.value)} className="bg-background" />
                </div>
                <div>
                  <Button type="submit" size="sm" className="rounded-full" disabled={pwdBusy || !curPwd || !newPwd}>
                    {pwdBusy ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <ShieldCheck className="h-3.5 w-3.5" />}
                    {t('settings.updatePwd')}
                  </Button>
                </div>
              </form>
            </section>

            <section className="space-y-3 rounded-[20px] bg-muted p-5">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div>
                  <h2 className="text-sm font-medium">{t('settings.versionPathsTitle')}</h2>
                  <p className="text-xs text-muted-foreground">
                    {t('settings.currentVersionLabel')}{' '}
                    <span className="font-mono font-medium text-foreground">v{String(cfg.version || '—')}</span>
                    {updateInfo?.manager?.has_update && (
                      <Badge variant="secondary" className="ml-2 rounded-full text-amber-500">
                        {t('settings.newVersionBadge', {v: String(updateInfo.manager.latest || '')})}
                      </Badge>
                    )}
                  </p>
                </div>
                <Button variant="outline" size="sm" className="rounded-full" disabled={checkingUpdate} onClick={() => void handleCheckUpdate()}>
                  {checkingUpdate ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <RefreshCw className="h-3.5 w-3.5" />}
                  {t('settings.checkUpdateBtn')}
                </Button>
              </div>
              <div className="grid gap-1.5 rounded-xl bg-background/60 p-3 font-mono text-[11px] text-muted-foreground">
                <div>{t('settings.accountsDir')}{String(cfg.accounts_dir || '—')}</div>
                <div>{t('settings.usageDir')}{String(cfg.usage_dir || '—')}</div>
                <div>{t('settings.logDir')}{String(cfg.log_dir || '—')}</div>
                <div>{t('settings.settingsFile')}{String(cfg.settings_file || '—')}</div>
              </div>

              {canShutdown && (
                <div className="pt-2">
                  <ConfirmDialog
                    title={t('settings.shutdownConfirmTitle')}
                    description={t('settings.shutdownConfirmDesc')}
                    confirmText={t('settings.shutdownConfirmBtn')}
                    destructive
                    onConfirm={async () => {
                      await qoderApi.shutdown();
                      notify.warn(t('settings.shuttingDown'));
                    }}
                    trigger={
                      <Button variant="outline" size="sm" className="rounded-full text-red-500">
                        <Power className="h-3.5 w-3.5" />
                        {t('settings.shutdownBtn')}
                      </Button>
                    }
                  />
                </div>
              )}
            </section>
          </TabsContent>

          {/* 4. 更新日志 */}
          <TabsContent value="changelog">
            <ChangelogPanel />
          </TabsContent>

          {/* 5. 关于 */}
          <TabsContent value="about">
            <section className="space-y-3 rounded-[20px] bg-muted p-5 text-xs leading-6 text-muted-foreground">
              <h2 className="text-sm font-medium text-foreground">{t('settings.aboutTitle')}</h2>
              <p>
                <RichText text={t('settings.aboutBody')} />
              </p>
              <div className="flex flex-wrap gap-2 pt-2">
                <Button variant="outline" size="sm" className="rounded-full" asChild>
                  <a href="https://github.com/winter-maple/qoder-manager" target="_blank" rel="noreferrer">
                    {t('settings.githubRepo')}
                  </a>
                </Button>
                <Button variant="outline" size="sm" className="rounded-full" asChild>
                  <a href="https://github.com/winter-maple/qoder-manager/releases" target="_blank" rel="noreferrer">
                    {t('settings.viewReleases')}
                  </a>
                </Button>
              </div>
            </section>
          </TabsContent>
        </Tabs>
      )}
      {children}
    </div>
  );
}
