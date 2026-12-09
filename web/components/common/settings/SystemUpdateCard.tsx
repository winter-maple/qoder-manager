'use client';

import {useCallback, useEffect, useRef, useState} from 'react';
import {
  CheckCircle2,
  Download,
  ExternalLink,
  Loader2,
  RefreshCw,
  Trash2,
  TriangleAlert,
} from 'lucide-react';

import {ConfirmDialog} from '@/components/common/layout/ConfirmDialog';
import {Badge} from '@/components/ui/badge';
import {Button} from '@/components/ui/button';
import {errText, systemApi} from '@/lib/api';
import {useI18n} from '@/lib/i18n/provider';
import {notify} from '@/lib/toast';
import type {InstallMode, UpdateCheck, UpdateStatus} from '@/lib/types';

function modeLabelKey(mode?: InstallMode | string): string {
  switch (mode) {
    case 'windows_installer':
      return 'settings.sysUpdateModeInstaller';
    case 'windows_portable':
      return 'settings.sysUpdateModePortable';
    case 'docker':
      return 'settings.sysUpdateModeDocker';
    default:
      return 'settings.sysUpdateModeSource';
  }
}

function stepLabelKey(step: string): string {
  switch (step) {
    case 'checking':
      return 'settings.sysUpdateStepChecking';
    case 'downloading':
      return 'settings.sysUpdateStepDownloading';
    case 'verifying':
      return 'settings.sysUpdateStepVerifying';
    case 'applying':
      return 'settings.sysUpdateStepApplying';
    case 'launching_installer':
      return 'settings.sysUpdateStepLaunching';
    case 'restarting':
      return 'settings.sysUpdateStepRestarting';
    case 'rolling_back':
      return 'settings.sysUpdateStepRollingBack';
    case 'done':
      return 'settings.sysUpdateStepDone';
    case 'failed':
      return 'settings.sysUpdateStepFailed';
    default:
      return 'settings.sysUpdateStepChecking';
  }
}

function blockedReasonKey(reason: string): string {
  switch (reason) {
    case 'disabled':
      return 'settings.sysUpdateBlockedDisabled';
    case 'container':
      return 'settings.sysUpdateBlockedContainer';
    case 'remote':
      return 'settings.sysUpdateBlockedRemote';
    case 'installer_missing':
      return 'settings.sysUpdateBlockedInstallerMissing';
    case 'lookup_failed':
      return 'settings.sysUpdateBlockedLookupFailed';
    default:
      return '';
  }
}

export function SystemUpdateCard({
  currentVersion,
  updateInfo,
  checkingUpdate,
  onCheckUpdate,
  onVersionRefreshed,
}: {
  currentVersion: string;
  updateInfo?: UpdateCheck | null;
  checkingUpdate: boolean;
  onCheckUpdate: () => Promise<void>;
  onVersionRefreshed: () => void;
}) {
  const {t} = useI18n();
  const [status, setStatus] = useState<UpdateStatus | null>(null);
  const [starting, setStarting] = useState(false);
  const [reconnecting, setReconnecting] = useState(false);
  const [clearing, setClearing] = useState(false);
  const mountedRef = useRef(true);
  const pollTimerRef = useRef<number | null>(null);
  const reconnectAttemptsRef = useRef(0);
  const wasRunningRef = useRef(false);
  const statusRef = useRef<UpdateStatus | null>(null);
  const startingRef = useRef(false);
  const currentVersionRef = useRef(currentVersion);
  const onVersionRefreshedRef = useRef(onVersionRefreshed);
  const pollStatusRef = useRef<() => Promise<void>>(async () => {});

  statusRef.current = status;
  startingRef.current = starting;
  currentVersionRef.current = currentVersion;
  onVersionRefreshedRef.current = onVersionRefreshed;

  const clearTimer = useCallback(() => {
    if (pollTimerRef.current !== null) {
      window.clearTimeout(pollTimerRef.current);
      pollTimerRef.current = null;
    }
  }, []);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      clearTimer();
    };
  }, [clearTimer]);

  const scheduleReconnect = useCallback((expectedVersion: string) => {
    clearTimer();
    if (!mountedRef.current) return;
    setReconnecting(true);
    reconnectAttemptsRef.current = 0;
    const baseVersion = currentVersionRef.current;

    const tick = async () => {
      if (!mountedRef.current) return;
      reconnectAttemptsRef.current += 1;
      try {
        const ver = await systemApi.versions();
        if (!mountedRef.current) return;
        const nextStatus = await systemApi.updateStatus().catch(() => null);
        if (!mountedRef.current) return;
        if (nextStatus) setStatus(nextStatus);

        const versionChanged = Boolean(
          ver.manager && (
            (expectedVersion && ver.manager === expectedVersion)
            || (baseVersion && ver.manager !== baseVersion)
          ),
        );

        if (nextStatus && !nextStatus.running) {
          if (nextStatus.ok === false || nextStatus.step === 'failed' || nextStatus.rolled_back) {
            setReconnecting(false);
            notify.err(nextStatus.error || t('settings.sysUpdateStepFailed'));
            return;
          }
          if (nextStatus.ok === true || versionChanged) {
            setReconnecting(false);
            notify.ok(t('settings.sysUpdateReconnected', {v: ver.manager || expectedVersion}));
            onVersionRefreshedRef.current();
            return;
          }
        } else if (nextStatus === null && versionChanged) {
          setReconnecting(false);
          notify.ok(t('settings.sysUpdateReconnected', {v: ver.manager}));
          onVersionRefreshedRef.current();
          return;
        }
      } catch {
        // Expected while desktop installer/gateway is restarting
      }
      if (reconnectAttemptsRef.current >= 60) {
        if (mountedRef.current) {
          setReconnecting(false);
          setStatus((prev) => (prev ? {...prev, running: false, restarting: false} : prev));
          notify.warn(t('settings.sysUpdateReconnectTimeout'));
        }
        return;
      }
      pollTimerRef.current = window.setTimeout(() => void tick(), 1500);
    };

    pollTimerRef.current = window.setTimeout(() => void tick(), 1800);
  }, [clearTimer, t]);

  const pollStatus = useCallback(async () => {
    if (!mountedRef.current) return;
    try {
      const st = await systemApi.updateStatus();
      if (!mountedRef.current) return;
      setStatus(st);
      if (st.restarting || st.step === 'launching_installer' || st.step === 'restarting') {
        wasRunningRef.current = true;
        scheduleReconnect(st.to_version || '');
        return;
      }
      if (st.running) {
        wasRunningRef.current = true;
        clearTimer();
        pollTimerRef.current = window.setTimeout(() => void pollStatusRef.current(), 1200);
      } else {
        if (wasRunningRef.current && st.ok === true && st.to_version) {
          onVersionRefreshedRef.current();
        }
        wasRunningRef.current = false;
      }
    } catch {
      if (!mountedRef.current) return;
      if (statusRef.current?.running || startingRef.current) {
        scheduleReconnect(statusRef.current?.to_version || '');
      }
    }
  }, [clearTimer, scheduleReconnect]);

  pollStatusRef.current = pollStatus;

  useEffect(() => {
    void pollStatusRef.current();
  }, []);

  async function handleStartUpdate() {
    startingRef.current = true;
    setStarting(true);
    try {
      await systemApi.startUpdate('manager', 'release');
      notify.info(t('settings.sysUpdateStarted'));
      await pollStatusRef.current();
    } catch (e) {
      notify.err(errText(e));
    } finally {
      startingRef.current = false;
      if (mountedRef.current) setStarting(false);
    }
  }

  async function handleClearStatus() {
    setClearing(true);
    try {
      await systemApi.clearUpdateStatus();
      if (mountedRef.current) setStatus(null);
    } catch (e) {
      notify.err(errText(e));
    } finally {
      if (mountedRef.current) setClearing(false);
    }
  }

  const mgr = updateInfo?.manager;
  const installMode = mgr?.install_mode || status?.install_mode || 'source';
  const hasUpdate = Boolean(mgr?.has_update);
  const canApply = Boolean(hasUpdate && mgr?.can_apply);
  const blockedRaw = (mgr?.blocked_reasons || []).filter((r) => r !== 'up_to_date');
  const blocked = blockedRaw
    .map(blockedReasonKey)
    .filter(Boolean);
  const showBlockedBanner = !canApply && blocked.length > 0 && (hasUpdate || blockedRaw.includes('lookup_failed'));
  const busy = starting || Boolean(status?.running) || reconnecting;
  const showBanner = Boolean(status && (status.running || status.ok !== null || status.logs.length > 0)) || reconnecting;

  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="space-y-1">
          <h2 className="text-sm font-medium">{t('settings.versionPathsTitle')}</h2>
          <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
            <span>
              {t('settings.currentVersionLabel')}{' '}
              <span className="font-mono font-medium text-foreground">v{currentVersion || '—'}</span>
            </span>
            <Badge variant="outline" className="rounded-full text-[10px]">
              {t(modeLabelKey(installMode))}
            </Badge>
            {hasUpdate && (
              <Badge variant="secondary" className="rounded-full text-amber-500">
                {t('settings.newVersionBadge', {v: String(mgr?.latest || '')})}
              </Badge>
            )}
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <Button
            variant="outline"
            size="sm"
            className="rounded-full"
            disabled={checkingUpdate || busy}
            onClick={() => void onCheckUpdate()}
          >
            {checkingUpdate ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <RefreshCw className="h-3.5 w-3.5" />}
            {t('settings.checkUpdateBtn')}
          </Button>

          {hasUpdate && canApply && (
            <ConfirmDialog
              title={t('settings.sysUpdateConfirmTitle', {v: String(mgr?.latest || '')})}
              description={t(
                installMode === 'windows_installer'
                  ? 'settings.sysUpdateConfirmDescInstaller'
                  : 'settings.sysUpdateConfirmDescSource',
                {v: String(mgr?.latest || '')},
              )}
              confirmText={t('settings.sysUpdateBtn')}
              onConfirm={handleStartUpdate}
              trigger={
                <Button size="sm" className="rounded-full" disabled={busy}>
                  {busy ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Download className="h-3.5 w-3.5" />}
                  {t('settings.sysUpdateBtn')}
                </Button>
              }
            />
          )}

          {mgr?.url && hasUpdate && (
            <Button variant="ghost" size="sm" className="rounded-full text-xs" asChild>
              <a href={mgr.url} target="_blank" rel="noreferrer">
                <ExternalLink className="h-3.5 w-3.5" />
                {t('settings.sysUpdateReleaseLink')}
              </a>
            </Button>
          )}
        </div>
      </div>

      {showBlockedBanner && (
        <div className="flex items-start gap-2 rounded-xl border border-amber-500/30 bg-amber-500/10 px-3 py-2 text-xs text-amber-600 dark:text-amber-400">
          <TriangleAlert className="mt-0.5 h-3.5 w-3.5 shrink-0" />
          <div className="space-y-0.5">
            {blocked.map((k) => (
              <div key={k}>{t(k)}</div>
            ))}
          </div>
        </div>
      )}

      {showBanner && (
        <div className="space-y-2 rounded-xl border border-border bg-background/70 p-3 text-xs">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2 font-medium">
              {reconnecting || status?.running ? (
                <Loader2 className="h-3.5 w-3.5 animate-spin text-sky-500" />
              ) : status?.ok ? (
                <CheckCircle2 className="h-3.5 w-3.5 text-emerald-500" />
              ) : (
                <TriangleAlert className="h-3.5 w-3.5 text-red-500" />
              )}
              <span>
                {reconnecting
                  ? t('settings.sysUpdateReconnecting')
                  : t(stepLabelKey(status?.step || ''))}
              </span>
              {status?.to_version && (
                <span className="font-mono text-[11px] text-muted-foreground">
                  v{status.to_version}
                </span>
              )}
            </div>
            {!busy && (
              <Button
                variant="ghost"
                size="sm"
                className="h-6 rounded-full px-2 text-[11px]"
                disabled={clearing}
                onClick={() => void handleClearStatus()}
              >
                <Trash2 className="h-3 w-3" />
                {t('settings.sysUpdateClearStatus')}
              </Button>
            )}
          </div>

          {status?.error && (
            <div className="rounded-lg bg-red-500/10 px-2.5 py-1.5 font-mono text-[11px] text-red-500">
              {status.error}
              {status.rolled_back ? ` (${t('settings.sysUpdateRolledBack')})` : ''}
            </div>
          )}

          {status && status.logs.length > 0 && (
            <div className="max-h-32 overflow-y-auto rounded-lg bg-muted/60 p-2 font-mono text-[11px] leading-5 text-muted-foreground">
              {status.logs.slice(-12).map((line, idx) => (
                <div key={idx} className={line.level === 'error' ? 'text-red-500' : undefined}>
                  {line.text}
                </div>
              ))}
            </div>
          )}
        </div>
      )}
    </div>
  );
}
