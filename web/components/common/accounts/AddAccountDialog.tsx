'use client';

import {useCallback, useEffect, useRef, useState} from 'react';
import {QRCodeSVG} from 'qrcode.react';
import {
  Loader2,
  CheckCircle2,
  AlertTriangle,
  ExternalLink,
  Eye,
  EyeOff,
  KeyRound,
  Laptop,
  QrCode,
  RefreshCw,
} from 'lucide-react';
import {notify} from '@/lib/toast';
import {useI18n} from '@/lib/i18n/provider';
import {translateBackendMessage} from '@/lib/i18n/tasklog';
import {accountApi, qoderApi, errText, type QoderDesktopCred} from '@/lib/api';
import {useRealm, type Realm} from '@/lib/realm-context';
import {Button} from '@/components/ui/button';
import {Badge} from '@/components/ui/badge';
import {Input} from '@/components/ui/input';
import {Label} from '@/components/ui/label';
import {Tabs, TabsList, TabsTrigger} from '@/components/ui/tabs';
import {CopyButton} from '@/components/ui/copy-button';
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogTitle,
  DialogDescription,
  DialogHeader,
} from '@/components/animate-ui/radix/dialog';

export interface ReloginTarget {
  uid: string;
  nickname?: string;
  realm: Realm;
  file?: string;
  panel_disabled?: boolean;
}

type OAuthPhase = 'idle' | 'loading' | 'waiting' | 'success' | 'error';

export function AddAccountDialog({
  open,
  onOpenChange,
  onSuccess,
  target,
}: {
  open: boolean;
  onOpenChange: (v: boolean) => void;
  onSuccess?: () => void;
  upstreamId?: number | null;
  target?: ReloginTarget | null;
}) {
  const {t} = useI18n();
  const {realm: uiRealm} = useRealm();
  const [selectedRealm, setSelectedRealm] = useState<Realm>(target?.realm ?? uiRealm);
  const [mode, setMode] = useState<'oauth' | 'pat' | 'desktop'>('oauth');

  // OAuth state
  const [phase, setPhase] = useState<OAuthPhase>('idle');
  const [authUrl, setAuthUrl] = useState('');
  const [userCode, setUserCode] = useState('');
  const [message, setMessage] = useState('');
  const [successName, setSuccessName] = useState('');
  const tRef = useRef(t);
  tRef.current = t;
  const stateRef = useRef('');
  const timerRef = useRef<number | null>(null);
  const closeTimerRef = useRef<number | null>(null);
  const genRef = useRef(0);
  const pollingRef = useRef(false);

  // PAT state
  const [pat, setPat] = useState('');
  const [patVisible, setPatVisible] = useState(false);
  const [patBusy, setPatBusy] = useState(false);

  // Desktop scan state
  const [scanning, setScanning] = useState(false);
  const [detected, setDetected] = useState<QoderDesktopCred[]>([]);
  const [poolUids, setPoolUids] = useState<string[]>([]);
  const [importingPath, setImportingPath] = useState<string | null>(null);

  const realm: Realm = target?.realm ?? selectedRealm;

  const stopPoll = useCallback(() => {
    genRef.current += 1;
    if (timerRef.current !== null) {
      window.clearInterval(timerRef.current);
      timerRef.current = null;
    }
    if (closeTimerRef.current !== null) {
      window.clearTimeout(closeTimerRef.current);
      closeTimerRef.current = null;
    }
    stateRef.current = '';
    pollingRef.current = false;
  }, []);

  useEffect(() => {
    if (open) {
      setSelectedRealm(target?.realm ?? uiRealm);
      if (target) setMode('oauth');
    } else {
      stopPoll();
      setPhase('idle');
      setAuthUrl('');
      setUserCode('');
      setMessage('');
      setSuccessName('');
      setPat('');
      setPatVisible(false);
    }
  }, [open, target, uiRealm, stopPoll]);

  useEffect(() => () => stopPoll(), [stopPoll]);

  const onSuccessRef = useRef(onSuccess);
  onSuccessRef.current = onSuccess;
  const onOpenChangeRef = useRef(onOpenChange);
  onOpenChangeRef.current = onOpenChange;
  const targetUid = target?.uid;

  const notifyAdded = useCallback(() => {
    window.dispatchEvent(new Event('workbuddy-manager:accounts-changed'));
    onSuccessRef.current?.();
  }, []);

  const startOAuth = useCallback(async (r: Realm, expectedUid?: string) => {
    stopPoll();
    const gen = genRef.current;
    setPhase('loading');
    setAuthUrl('');
    setUserCode('');
    setMessage('');
    setSuccessName('');
    try {
      const data = await accountApi.start(r, undefined, undefined, undefined, expectedUid) as unknown as {
        state: string;
        authUrl: string;
        user_code?: string;
      };
      if (gen !== genRef.current) return;
      stateRef.current = data.state;
      setAuthUrl(data.authUrl || '');
      setUserCode(data.user_code || '');
      setPhase('waiting');

      const tick = async () => {
        if (gen !== genRef.current || pollingRef.current || !stateRef.current) return;
        pollingRef.current = true;
        try {
          const res = await accountApi.poll(stateRef.current, r);
          if (gen !== genRef.current) return;
          const status = String(res.status);
          if (status === 'success') {
            stopPoll();
            const closeGen = genRef.current;
            setPhase('success');
            const name = res.nickname || res.uid || '';
            setSuccessName(name);
            notify.ok(tRef.current('addAccount.addedOk'), name);
            notifyAdded();
            closeTimerRef.current = window.setTimeout(() => {
              closeTimerRef.current = null;
              if (closeGen === genRef.current) onOpenChangeRef.current(false);
            }, 1200);
          } else if (status === 'expired' || status === 'invalid' || status === 'error' || status === 'realm_mismatch' || status === 'account_mismatch') {
            stopPoll();
            setPhase('error');
            const detail = (res as {message?: string; error?: string}).message
              || (res as {error?: string}).error
              || '';
            setMessage(detail);
          }
        } catch {
          /* transient network blip */
        } finally {
          pollingRef.current = false;
        }
      };

      timerRef.current = window.setInterval(tick, 2000);
    } catch (e) {
      if (gen !== genRef.current) return;
      setPhase('error');
      setMessage(errText(e));
    }
  }, [notifyAdded, stopPoll]);

  useEffect(() => {
    if (open && mode === 'oauth') {
      void startOAuth(realm, targetUid);
    } else {
      stopPoll();
    }
  }, [open, mode, realm, targetUid, startOAuth, stopPoll]);

  const scanDesktop = useCallback(async () => {
    setScanning(true);
    try {
      const res = await qoderApi.scanDesktop();
      setDetected(
        (res.detected || []).filter((item) => item.readable !== false && item.valid !== false),
      );
      setPoolUids(res.pool_uids || []);
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setScanning(false);
    }
  }, []);

  useEffect(() => {
    if (open && mode === 'desktop') {
      void scanDesktop();
    }
  }, [open, mode, scanDesktop]);

  async function submitPat(e: React.FormEvent) {
    e.preventDefault();
    const cleaned = pat.trim();
    if (!cleaned || patBusy) return;
    setPatBusy(true);
    try {
      const res = await qoderApi.importPat(cleaned, realm);
      notify.ok(t('addAccount.patImportOk'), res.nickname || res.uid);
      setPat('');
      notifyAdded();
      onOpenChange(false);
    } catch (err) {
      notify.err(errText(err));
    } finally {
      setPatBusy(false);
    }
  }

  async function importOneDesktop(item: QoderDesktopCred) {
    setImportingPath(item.path);
    try {
      const r: Realm = item.realm === 'intl' || item.realm === 'global' ? 'global' : 'cn';
      await qoderApi.importDesktop({path: item.path, realm: r});
      notify.ok(t('addAccount.desktopImportOneOk'), item.nickname || item.uid || item.path);
      notifyAdded();
      await scanDesktop();
    } catch (err) {
      notify.err(errText(err));
    } finally {
      setImportingPath(null);
    }
  }

  async function importAllDesktop() {
    setImportingPath('__all__');
    try {
      const res = await qoderApi.importDesktop({all: true});
      notify.ok(t('addAccount.desktopImportAllOk', {n: res.imported?.length ?? 0}));
      notifyAdded();
      onOpenChange(false);
    } catch (err) {
      notify.err(errText(err));
    } finally {
      setImportingPath(null);
    }
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-[500px]" showCloseButton>
        <DialogHeader>
          <DialogTitle>
            {target
              ? t('addAccount.reauthTitle', {name: target.nickname || target.uid.slice(0, 8)})
              : t('addAccount.title', {
                  realm:
                    mode === 'desktop'
                      ? t('addAccount.localScanMode')
                      : realm === 'global'
                        ? t('realm.global')
                        : t('realm.cn'),
                })}
          </DialogTitle>
          <DialogDescription>
            {t('addAccount.qoderDesc')}
          </DialogDescription>
        </DialogHeader>
        <DialogBody className="max-h-[min(75vh,640px)]">
          <div className="space-y-4 px-5 pb-5">
          {!target && (
            <div className="flex flex-wrap items-center justify-between gap-2">
              <Tabs value={mode} onValueChange={(v) => setMode(v as 'oauth' | 'pat' | 'desktop')}>
                <TabsList className="rounded-full">
                  <TabsTrigger value="oauth" className="rounded-full text-xs">
                    <QrCode className="mr-1.5 h-3.5 w-3.5" />
                    {t('addAccount.tabOAuth')}
                  </TabsTrigger>
                  <TabsTrigger value="pat" className="rounded-full text-xs">
                    <KeyRound className="mr-1.5 h-3.5 w-3.5" />
                    {t('addAccount.tabPat')}
                  </TabsTrigger>
                  <TabsTrigger value="desktop" className="rounded-full text-xs">
                    <Laptop className="mr-1.5 h-3.5 w-3.5" />
                    {t('addAccount.tabDesktop')}
                  </TabsTrigger>
                </TabsList>
              </Tabs>

              {mode !== 'desktop' && (
                <div className="inline-flex rounded-full bg-muted p-0.5 text-xs">
                  <button
                    type="button"
                    onClick={() => setSelectedRealm('cn')}
                    className={`rounded-full px-2.5 py-1 transition-colors ${
                      realm === 'cn' ? 'bg-background font-medium text-foreground shadow-xs' : 'text-muted-foreground'
                    }`}
                  >
                    {t('realm.cn')}
                  </button>
                  <button
                    type="button"
                    onClick={() => setSelectedRealm('global')}
                    className={`rounded-full px-2.5 py-1 transition-colors ${
                      realm === 'global' ? 'bg-background font-medium text-foreground shadow-xs' : 'text-muted-foreground'
                    }`}
                  >
                    {t('realm.global')}
                  </button>
                </div>
              )}
            </div>
          )}

          {mode === 'oauth' && (
            <div className="flex flex-col items-center gap-4 rounded-[20px] bg-muted p-5 text-center">
              {phase === 'loading' && (
                <div className="flex flex-col items-center gap-2 py-8">
                  <Loader2 className="h-6 w-6 animate-spin text-muted-foreground" />
                  <p className="text-xs text-muted-foreground">{t('addAccount.requestingDevice')}</p>
                </div>
              )}

              {phase === 'waiting' && (
                <>
                  {authUrl && (
                    <div className="rounded-2xl bg-white p-3">
                      <QRCodeSVG value={authUrl} size={172} />
                    </div>
                  )}
                  {userCode && (
                    <div className="flex items-center gap-2 rounded-full bg-background px-3.5 py-1.5">
                      <span className="text-[11px] text-muted-foreground">{t('addAccount.userCode')}</span>
                      <span className="font-mono text-sm font-semibold tracking-wider">{userCode}</span>
                      <CopyButton value={userCode} label="" className="h-6 w-6" />
                    </div>
                  )}
                  <p className="text-xs text-muted-foreground">{t('addAccount.openBrowserHint')}</p>
                  <div className="flex flex-wrap items-center justify-center gap-2">
                    {authUrl && (
                      <Button asChild size="sm" className="rounded-full">
                        <a href={authUrl} target="_blank" rel="noopener noreferrer">
                          <ExternalLink className="h-3.5 w-3.5" />
                          {t('addAccount.openBrowserBtn')}
                        </a>
                      </Button>
                    )}
                    {authUrl && <CopyButton value={authUrl} label={t('addAccount.copyLink')} className="h-8 rounded-full px-3 text-xs" />}
                    <Button variant="outline" size="sm" className="rounded-full" onClick={() => void startOAuth(realm, targetUid)}>
                      <RefreshCw className="h-3.5 w-3.5" />
                      {t('addAccount.refetch')}
                    </Button>
                  </div>
                </>
              )}

              {phase === 'success' && (
                <div className="flex flex-col items-center gap-2 py-6">
                  <CheckCircle2 className="h-8 w-8 text-emerald-500" />
                  <p className="text-sm font-medium">{t('addAccount.authSuccess', {name: successName})}</p>
                </div>
              )}

              {phase === 'error' && (
                <div className="flex flex-col items-center gap-3 py-6">
                  <AlertTriangle className="h-7 w-7 text-amber-500" />
                  <p className="text-xs text-muted-foreground">
                    {message ? translateBackendMessage(message) : t('addAccount.authFailed')}
                  </p>
                  <Button variant="outline" size="sm" className="rounded-full" onClick={() => void startOAuth(realm, targetUid)}>
                    <RefreshCw className="h-3.5 w-3.5" />
                    {t('addAccount.retry')}
                  </Button>
                </div>
              )}
            </div>
          )}

          {mode === 'pat' && (
            <form onSubmit={submitPat} className="space-y-4 rounded-[20px] bg-muted p-4">
              <div className="space-y-1.5">
                <Label htmlFor="qoder-pat" className="text-xs text-muted-foreground">
                  {t('addAccount.patLabel', {
                    realm: realm === 'global' ? t('settings.realmIntlOption') : t('settings.realmCnOption'),
                  })}
                </Label>
                <div className="relative">
                  <Input
                    id="qoder-pat"
                    type={patVisible ? 'text' : 'password'}
                    value={pat}
                    onChange={(e) => setPat(e.target.value)}
                    placeholder={t('addAccount.patPlaceholder')}
                    className="bg-background pr-9 font-mono text-xs"
                    autoComplete="off"
                    spellCheck={false}
                  />
                  <button
                    type="button"
                    onClick={() => setPatVisible((v) => !v)}
                    aria-label={patVisible ? t('addAccount.patHide') : t('addAccount.patShow')}
                    className="absolute inset-y-0 right-0 flex items-center px-2.5 text-muted-foreground hover:text-foreground"
                  >
                    {patVisible ? <EyeOff className="h-3.5 w-3.5" /> : <Eye className="h-3.5 w-3.5" />}
                  </button>
                </div>
              </div>
              <div className="flex justify-end">
                <Button type="submit" size="sm" className="rounded-full" disabled={patBusy || !pat.trim()}>
                  {patBusy && <Loader2 className="h-3.5 w-3.5 animate-spin" />}
                  {t('addAccount.patImportBtn')}
                </Button>
              </div>
            </form>
          )}

          {mode === 'desktop' && (
            <div className="space-y-3 rounded-[20px] bg-muted p-4">
              <div className="flex items-center justify-between gap-2">
                <span className="text-xs text-muted-foreground">
                  {t('addAccount.desktopScanTitle')}
                </span>
                <div className="flex items-center gap-1.5">
                  <Button variant="outline" size="sm" className="h-7 rounded-full text-xs" onClick={() => void scanDesktop()} disabled={scanning}>
                    {scanning ? <Loader2 className="h-3 w-3 animate-spin" /> : <RefreshCw className="h-3 w-3" />}
                    {t('addAccount.desktopRescan')}
                  </Button>
                  {detected.length > 0 && (
                    <Button size="sm" className="h-7 rounded-full text-xs" onClick={() => void importAllDesktop()} disabled={importingPath !== null}>
                      {t('addAccount.desktopImportAll')}
                    </Button>
                  )}
                </div>
              </div>

              {scanning ? (
                <div className="flex items-center justify-center gap-2 py-8 text-xs text-muted-foreground">
                  <Loader2 className="h-4 w-4 animate-spin" />
                  {t('addAccount.desktopScanning')}
                </div>
              ) : detected.length === 0 ? (
                <p className="py-6 text-center text-xs text-muted-foreground">
                  {t('addAccount.desktopEmpty')}
                </p>
              ) : (
                <div className="max-h-60 space-y-2 overflow-y-auto">
                  {detected.map((item) => {
                    const inPool = item.uid ? poolUids.includes(item.uid) : false;
                    return (
                      <div key={item.path} className="flex items-center justify-between gap-2 rounded-xl bg-background px-3 py-2 text-xs">
                        <div className="min-w-0 flex-1">
                          <div className="flex items-center gap-1.5">
                            <span className="truncate font-medium">{item.nickname || item.uid?.slice(0, 8) || t('addAccount.desktopUnknown')}</span>
                            <Badge variant="secondary" className="h-4 rounded-full px-1.5 text-[10px]">
                              {item.realm === 'intl' ? t('realm.global') : t('realm.cn')}
                            </Badge>
                            {inPool && (
                              <Badge variant="outline" className="h-4 rounded-full px-1.5 text-[10px] text-emerald-500">
                                {t('addAccount.desktopInPool')}
                              </Badge>
                            )}
                          </div>
                          <div className="truncate font-mono text-[10px] text-muted-foreground">{item.path}</div>
                        </div>
                        <Button
                          size="sm"
                          variant={inPool ? 'outline' : 'default'}
                          className="h-7 shrink-0 rounded-full text-xs"
                          disabled={importingPath !== null}
                          onClick={() => void importOneDesktop(item)}
                        >
                          {importingPath === item.path ? <Loader2 className="h-3 w-3 animate-spin" /> : inPool ? t('addAccount.desktopUpdate') : t('addAccount.desktopImport')}
                        </Button>
                      </div>
                    );
                  })}
                </div>
              )}
            </div>
          )}
          </div>
        </DialogBody>
      </DialogContent>
    </Dialog>
  );
}
