'use client';

import {useEffect, useState} from 'react';
import {Loader2, Save} from 'lucide-react';
import {notify} from '@/lib/toast';
import {useI18n} from '@/lib/i18n/provider';
import {qoderApi, errText} from '@/lib/api';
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

export interface GatewayCoreCardProps {
  rawCfg: Record<string, unknown> | undefined;
  isInitialLoading: boolean;
  onSaved: () => Promise<unknown> | void;
}

/** 网关核心策略卡片：默认区域、思考/工具回显模式、单账号并发上限与系统提示词/联网开关 */
export function GatewayCoreCard({rawCfg, isInitialLoading, onSaved}: GatewayCoreCardProps) {
  const {t} = useI18n();
  const cfg = rawCfg ?? {};

  const [realm, setRealm] = useState('cn');
  const [omitSysPrompt, setOmitSysPrompt] = useState(false);
  const [identityGuard, setIdentityGuard] = useState(false);
  const [webTools, setWebTools] = useState(false);
  const [toolEchoMode, setToolEchoMode] = useState('__default__');
  const [anthropicThinking, setAnthropicThinking] = useState('__default__');
  const [teamMaxConcurrency, setTeamMaxConcurrency] = useState('');
  const [saving, setSaving] = useState(false);

  const identityGuardEnv = String(cfg.identity_guard_env || '').trim();
  const webToolsEnv = String(cfg.web_tools_enabled_env || '').trim();
  const toolEchoModeEnv = String(cfg.tool_echo_mode_env || '').trim();
  const anthropicThinkingEnv = String(cfg.anthropic_thinking_env || '').trim();
  const teamMaxConcurrencyEnv = String(cfg.team_max_concurrency_env || '').trim();
  const effectiveTeamConcurrency = Number(cfg.team_max_concurrency || 1);

  useEffect(() => {
    if (!rawCfg) return;
    setRealm(String(rawCfg.current_realm || 'cn'));
    setOmitSysPrompt(Boolean(rawCfg.omit_default_system_prompt));
    setIdentityGuard(Boolean(rawCfg.identity_guard));
    setWebTools(Boolean(rawCfg.web_tools));
    const teSetting = String(rawCfg.tool_echo_mode_setting ?? '').trim().toLowerCase();
    setToolEchoMode(teSetting === 'strict' || teSetting === 'lenient' ? teSetting : '__default__');
    const atSetting = String(rawCfg.anthropic_thinking_setting ?? '').trim().toLowerCase();
    setAnthropicThinking(atSetting === 'empty' || atSetting === 'off' ? atSetting : '__default__');
    const concSetting = rawCfg.team_max_concurrency_setting;
    setTeamMaxConcurrency(
      typeof concSetting === 'number' && Number.isFinite(concSetting) && concSetting >= 1
        ? String(Math.trunc(concSetting))
        : '',
    );
  }, [rawCfg]);

  async function saveGatewaySettings() {
    const concRaw = teamMaxConcurrency.trim();
    let concPayload = 0;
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
    setSaving(true);
    try {
      const payload: Record<string, unknown> = {
        realm,
        omit_default_system_prompt: omitSysPrompt,
        team_max_concurrency: concPayload,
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
      notify.ok(t('settings.gatewaySaved'));
      await onSaved();
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setSaving(false);
    }
  }

  return (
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
          </Label>
          <Input
            type="number"
            min={1}
            max={16}
            step={1}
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
  );
}
