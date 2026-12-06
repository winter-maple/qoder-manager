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
      notify.warn('请先填写代理地址（例如 http://127.0.0.1:7890）');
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
          ? `出站代理已保存并立即生效（${saved.effective}）`
          : '出站代理已切换为直连并立即生效',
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
      notify.warn('请先填写代理地址再测试连通性');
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
        notify.ok(`连通性测试通过（${res.ms} ms）`);
      } else {
        notify.warn('连通性测试失败', res.error || '请检查代理服务是否正在运行');
      }
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setProxyProbing(false);
    }
  }

  async function saveGatewaySettings() {
    const concRaw = teamMaxConcurrency.trim();
    let concPayload: number = 0;
    if (concRaw !== '') {
      if (!/^\d+$/.test(concRaw)) {
        notify.warn('单账号并发上限必须为 1–16 的整数（留空则跟随环境变量/默认）');
        return;
      }
      const parsed = Number(concRaw);
      if (parsed < 1 || parsed > 16) {
        notify.warn('单账号并发上限范围应为 1–16（留空则恢复跟随环境变量/默认）');
        return;
      }
      concPayload = parsed;
    }
    setSaving(true);
    try {
      const payload: Record<string, unknown> = {
        realm,
        omit_default_system_prompt: omitSysPrompt,
        team_max_concurrency: concPayload,
        banned_models: bannedModels
          .split(/[\n,;]+/)
          .map((s) => s.trim())
          .filter(Boolean),
      };
      if (!identityGuardEnv) payload.identity_guard = identityGuard;
      if (!webToolsEnv) payload.web_tools = webTools;
      if (!toolEchoModeEnv) {
        payload.tool_echo_mode = toolEchoMode === '__default__' ? '' : toolEchoMode;
      }
      if (!anthropicThinkingEnv) {
        payload.anthropic_thinking = anthropicThinking === '__default__' ? '' : anthropicThinking;
      }
      await qoderApi.saveSettings(payload);
      notify.ok('网关配置已保存并立即生效');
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
      notify.ok('面板密码修改成功');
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
        notify.warn('版本检测失败', res.manager.error);
      } else if (res.manager?.has_update) {
        notify.ok(`发现新版本 v${res.manager.latest}`, `当前版本 v${res.manager.current}`);
      } else {
        notify.ok('当前已是最新版本', `v${res.manager?.current || cfg.version || ''}`);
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
        description="管理 Qoder Manager 网关策略、模型价目与系统运维"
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
                  <h2 className="text-sm font-medium">核心网关策略</h2>
                  <p className="text-xs text-muted-foreground">修改后即时生效，无需重启服务</p>
                </div>
                <Button size="sm" className="rounded-full" disabled={saving || isInitialLoading} onClick={() => void saveGatewaySettings()}>
                  {saving ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Save className="h-3.5 w-3.5" />}
                  保存配置
                </Button>
              </div>

              <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
                <div className="space-y-1.5">
                  <Label className="text-xs text-muted-foreground">默认全局出口区域</Label>
                  <Select value={realm} onValueChange={setRealm}>
                    <SelectTrigger className="bg-background"><SelectValue /></SelectTrigger>
                    <SelectContent>
                      <SelectItem value="cn">国内版 (qoder.com.cn)</SelectItem>
                      <SelectItem value="intl">国际版 (qoder.com)</SelectItem>
                    </SelectContent>
                  </Select>
                </div>

                <div className="space-y-1.5">
                  <Label className="text-xs text-muted-foreground">
                    Anthropic Thinking 块策略
                    {anthropicThinkingEnv && (
                      <span className="ml-1.5 text-[10px] text-amber-500">
                        (环境变量 QD_ANTHROPIC_THINKING={anthropicThinkingEnv} 锁定)
                      </span>
                    )}
                  </Label>
                  <Select value={anthropicThinking} onValueChange={setAnthropicThinking} disabled={Boolean(anthropicThinkingEnv)}>
                    <SelectTrigger className="bg-background"><SelectValue /></SelectTrigger>
                    <SelectContent>
                      <SelectItem value="__default__">默认（按客户端请求自动决定）</SelectItem>
                      <SelectItem value="empty">empty（强制输出空签名 thinking 块）</SelectItem>
                      <SelectItem value="off">off（强制关闭 thinking 块）</SelectItem>
                    </SelectContent>
                  </Select>
                </div>

                <div className="space-y-1.5">
                  <Label className="text-xs text-muted-foreground">
                    工具调用残片处理策略
                    {toolEchoModeEnv && (
                      <span className="ml-1.5 text-[10px] text-amber-500">
                        (环境变量 QD_TOOL_ECHO_MODE={toolEchoModeEnv} 锁定)
                      </span>
                    )}
                  </Label>
                  <Select value={toolEchoMode} onValueChange={setToolEchoMode} disabled={Boolean(toolEchoModeEnv)}>
                    <SelectTrigger className="bg-background"><SelectValue /></SelectTrigger>
                    <SelectContent>
                      <SelectItem value="__default__">默认（当前生效：{String(cfg.tool_echo_mode || 'strict')}）</SelectItem>
                      <SelectItem value="strict">strict（检测到残片直接报错让客户端重试，推荐）</SelectItem>
                      <SelectItem value="lenient">lenient（尽量剥离残片并保留正文继续输出）</SelectItem>
                    </SelectContent>
                  </Select>
                </div>

                <div className="space-y-1.5">
                  <Label className="text-xs text-muted-foreground">
                    单账号并发上限
                    <span className="ml-1.5 font-mono text-[10px] text-emerald-500">
                      (当前生效：{effectiveTeamConcurrency}
                      {teamMaxConcurrencyEnv ? ` · 环境变量=${teamMaxConcurrencyEnv}` : ''})
                    </span>
                  </Label>
                  <Input
                    type="number"
                    min={1}
                    max={16}
                    step={1}
                    value={teamMaxConcurrency}
                    onChange={(e) => setTeamMaxConcurrency(e.target.value)}
                    placeholder={`留空跟随环境变量/默认（当前 ${effectiveTeamConcurrency}）`}
                    className="bg-background font-mono"
                  />
                  <p className="text-[11px] text-muted-foreground">
                    限制单账号同时在飞请求数（1–16），保存后立即热生效，无需重启；留空则回退到 QD_TEAM_MAX_CONCURRENCY 或默认 1
                  </p>
                </div>

                <div className="flex flex-col justify-center gap-3 rounded-xl bg-background/60 p-3 md:col-span-2">
                  <div className="flex items-center justify-between gap-2">
                    <div>
                      <div className="text-xs font-medium">
                        出站身份句守卫
                        {identityGuardEnv && (
                          <span className="ml-1.5 text-[10px] text-amber-500">(环境变量锁定)</span>
                        )}
                      </div>
                      <div className="text-[11px] text-muted-foreground">中和第三方 Agent 品牌提示词，降低 10605 拒绝风险</div>
                    </div>
                    <Switch checked={identityGuard} onCheckedChange={setIdentityGuard} disabled={Boolean(identityGuardEnv)} />
                  </div>
                  <div className="flex items-center justify-between gap-2">
                    <div>
                      <div className="text-xs font-medium">省略默认 System Prompt</div>
                      <div className="text-[11px] text-muted-foreground">不注入 Qoder 内置基础系统提示词</div>
                    </div>
                    <Switch checked={omitSysPrompt} onCheckedChange={setOmitSysPrompt} />
                  </div>
                  <div className="flex items-center justify-between gap-2">
                    <div>
                      <div className="text-xs font-medium">
                        本地 Web 工具代理 (web_search / web_fetch)
                        {webToolsEnv && (
                          <span className="ml-1.5 text-[10px] text-amber-500">(环境变量锁定)</span>
                        )}
                      </div>
                      <div className="text-[11px] text-muted-foreground">允许网关代跑客户端声明的内置联网搜索工具</div>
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
                      出站代理配置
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
                        {proxyCfg.effective ? `当前代理：${proxyCfg.effective}` : '当前直连（不走代理）'}
                      </Badge>
                    )}
                  </div>
                  <p className="text-xs text-muted-foreground">
                    控制网关访问上游服务器的网络出口；保存后立即热生效并清理旧连接池，无需重启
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
                    测试连通性
                  </Button>
                  <Button
                    size="sm"
                    className="rounded-full"
                    disabled={proxySaving || isInitialLoading}
                    onClick={() => void saveProxySettings()}
                  >
                    {proxySaving ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Save className="h-3.5 w-3.5" />}
                    保存代理
                  </Button>
                </div>
              </div>

              <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
                <div className="space-y-1.5">
                  <Label className="text-xs text-muted-foreground">出站代理模式</Label>
                  <Select
                    value={proxyMode}
                    onValueChange={(v) => {
                      setProxyMode(v as OutboundProxyMode);
                      setProxyProbeRes(null);
                    }}
                  >
                    <SelectTrigger className="bg-background"><SelectValue /></SelectTrigger>
                    <SelectContent>
                      <SelectItem value="direct">直连模式（强制不走代理，推荐）</SelectItem>
                      <SelectItem value="system">跟随系统代理（实时读取 Windows 系统代理）</SelectItem>
                      <SelectItem value="custom">自定义代理地址（HTTP / HTTPS）</SelectItem>
                      <SelectItem value="env">跟随启动环境变量（默认）</SelectItem>
                    </SelectContent>
                  </Select>
                </div>

                {proxyMode === 'custom' ? (
                  <div className="space-y-1.5">
                    <div className="flex items-center justify-between gap-2">
                      <Label className="text-xs text-muted-foreground">代理地址</Label>
                      {proxyCfg?.system_proxy_detected && proxyUrl.trim() !== proxyCfg.system_proxy_detected && (
                        <button
                          type="button"
                          className="text-[11px] text-blue-400 hover:underline"
                          onClick={() => setProxyUrl(proxyCfg.system_proxy_detected || '')}
                        >
                          填入系统代理 ({proxyCfg.system_proxy_detected})
                        </button>
                      )}
                    </div>
                    <Input
                      value={proxyUrl}
                      onChange={(e) => setProxyUrl(e.target.value)}
                      placeholder="例如：http://127.0.0.1:7890"
                      className="bg-background font-mono text-xs"
                    />
                  </div>
                ) : (
                  <div className="flex flex-col justify-center rounded-xl bg-background/60 px-3.5 py-2.5 text-xs">
                    {proxyMode === 'system' ? (
                      proxyCfg?.system_proxy_detected ? (
                        <div className="text-emerald-400">
                          检测到系统代理：<span className="font-mono">{proxyCfg.system_proxy_detected}</span>
                        </div>
                      ) : (
                        <div className="text-amber-400">
                          当前未检测到已开启的系统代理（将自动直连，开启 FlClash 等系统代理后自动生效）
                        </div>
                      )
                    ) : proxyMode === 'direct' ? (
                      <div className="text-muted-foreground">
                        强制直连上游服务器，忽略 Windows 系统代理与启动环境变量。
                      </div>
                    ) : (
                      <div className="text-muted-foreground">
                        {proxyCfg?.env_http_proxy
                          ? <>读取启动环境变量：<span className="font-mono text-foreground">{proxyCfg.env_http_proxy}</span></>
                          : '启动环境变量未设置 HTTP_PROXY / HTTPS_PROXY，当前等效直连。'}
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
                      连通成功 · <span className="font-mono">{proxyProbeRes.ms} ms</span> ·{' '}
                      {proxyProbeRes.effective ? `经 ${proxyProbeRes.effective}` : '直连'} →{' '}
                      <span className="font-mono">{proxyProbeRes.target}</span>
                      {proxyProbeRes.status ? ` (HTTP ${proxyProbeRes.status})` : ''}
                    </>
                  ) : (
                    <>
                      连通失败（<span className="font-mono">{proxyProbeRes.ms} ms</span>）：{proxyProbeRes.error || '无法连接到上游'}
                    </>
                  )}
                </div>
              )}

              <p className="text-[11px] text-muted-foreground">
                仅支持 <code className="font-mono">http://</code> 与 <code className="font-mono">https://</code> 协议（例如 FlClash / Clash 的 mixed-port 填{' '}
                <code className="font-mono">http://127.0.0.1:7890</code>）；若单账号已绑定独立代理，则以单账号配置优先。
              </p>
            </section>

            <section className="space-y-3 rounded-[20px] bg-muted p-5">
              <div className="flex items-center gap-2 text-sm font-medium">
                <Stethoscope className="h-4 w-4" />
                实时排队与可用性单次诊断
              </div>
              <p className="text-xs text-muted-foreground">
                向上游发送一次真实最小探测，检查当前区域与指定模型是否触发 10605 排队或额度受限（请勿高频连点）。
              </p>
              <div className="flex flex-wrap items-center gap-2">
                <Input
                  value={diagModel}
                  onChange={(e) => setDiagModel(e.target.value)}
                  placeholder="模型名，默认 auto"
                  className="h-8 max-w-xs bg-background font-mono text-xs"
                />
                <Button size="sm" variant="outline" className="rounded-full" disabled={diagBusy} onClick={() => void runQueueDiag()}>
                  {diagBusy ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Stethoscope className="h-3.5 w-3.5" />}
                  执行探测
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
                  <h2 className="text-sm font-medium">全局封禁模型名单</h2>
                  <p className="text-xs text-muted-foreground">每行一个模型 ID 或通配符；命中即本地拒绝，不转发上游也不扣额度</p>
                </div>
                <Button size="sm" className="rounded-full" disabled={saving || isInitialLoading} onClick={() => void saveGatewaySettings()}>
                  {saving ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Save className="h-3.5 w-3.5" />}
                  保存封禁列表
                </Button>
              </div>
              <Textarea
                value={bannedModels}
                onChange={(e) => setBannedModels(e.target.value)}
                rows={4}
                placeholder="例如：claude-opus-4-6"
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
                修改面板登录密码
              </div>
              <form onSubmit={handleChangePassword} className="grid max-w-md gap-3">
                <div className="space-y-1">
                  <Label className="text-xs text-muted-foreground">当前密码</Label>
                  <Input type="password" autoComplete="current-password" value={curPwd} onChange={(e) => setCurPwd(e.target.value)} className="bg-background" />
                </div>
                <div className="space-y-1">
                  <Label className="text-xs text-muted-foreground">新密码</Label>
                  <Input type="password" autoComplete="new-password" value={newPwd} onChange={(e) => setNewPwd(e.target.value)} className="bg-background" />
                </div>
                <div>
                  <Button type="submit" size="sm" className="rounded-full" disabled={pwdBusy || !curPwd || !newPwd}>
                    {pwdBusy ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <ShieldCheck className="h-3.5 w-3.5" />}
                    更新密码
                  </Button>
                </div>
              </form>
            </section>

            <section className="space-y-3 rounded-[20px] bg-muted p-5">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div>
                  <h2 className="text-sm font-medium">版本与运行路径</h2>
                  <p className="text-xs text-muted-foreground">
                    当前版本 <span className="font-mono font-medium text-foreground">v{String(cfg.version || '—')}</span>
                    {updateInfo?.manager?.has_update && (
                      <Badge variant="secondary" className="ml-2 rounded-full text-amber-500">
                        发现新版 {updateInfo.manager.latest}
                      </Badge>
                    )}
                  </p>
                </div>
                <Button variant="outline" size="sm" className="rounded-full" disabled={checkingUpdate} onClick={() => void handleCheckUpdate()}>
                  {checkingUpdate ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <RefreshCw className="h-3.5 w-3.5" />}
                  重新检测版本
                </Button>
              </div>
              <div className="grid gap-1.5 rounded-xl bg-background/60 p-3 font-mono text-[11px] text-muted-foreground">
                <div>账号目录：{String(cfg.accounts_dir || '—')}</div>
                <div>用量目录：{String(cfg.usage_dir || '—')}</div>
                <div>日志目录：{String(cfg.log_dir || '—')}</div>
                <div>配置文件：{String(cfg.settings_file || '—')}</div>
              </div>

              {canShutdown && (
                <div className="pt-2">
                  <ConfirmDialog
                    title="确认关闭 Qoder Manager 网关？"
                    description="关闭后需通过 start-qoder-proxy.bat 或启动脚本重新拉起服务。"
                    confirmText="关闭网关"
                    destructive
                    onConfirm={async () => {
                      await qoderApi.shutdown();
                      notify.warn('网关正在安全关闭…');
                    }}
                    trigger={
                      <Button variant="outline" size="sm" className="rounded-full text-red-500">
                        <Power className="h-3.5 w-3.5" />
                        关闭网关进程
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
              <h2 className="text-sm font-medium text-foreground">关于 Qoder Manager</h2>
              <p>
                <strong className="text-foreground">Qoder Manager</strong> 是内置纯 Python 零依赖双区反代网关与现代化 Web 控制台的一体化管理工具，支持 OpenAI Chat Completions、Responses API 与 Anthropic Messages 三协议转换。
              </p>
              <div className="flex flex-wrap gap-2 pt-2">
                <Button variant="outline" size="sm" className="rounded-full" asChild>
                  <a href="https://github.com/winter-maple/qoder-manager" target="_blank" rel="noreferrer">
                    GitHub 仓库 (winter-maple/qoder-manager)
                  </a>
                </Button>
                <Button variant="outline" size="sm" className="rounded-full" asChild>
                  <a href="https://github.com/winter-maple/qoder-manager/releases" target="_blank" rel="noreferrer">
                    查看 Releases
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
