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
  const {t, locale} = useI18n();
  const {realm: uiRealm} = useRealm();
  const [selectedRealm, setSelectedRealm] = useState<Realm>(target?.realm ?? uiRealm);
  const [mode, setMode] = useState<'oauth' | 'pat' | 'desktop'>('oauth');

  // OAuth state
  const [phase, setPhase] = useState<OAuthPhase>('idle');
  const [authUrl, setAuthUrl] = useState('');
  const [userCode, setUserCode] = useState('');
  const [message, setMessage] = useState('');
  const stateRef = useRef('');
  const timerRef = useRef<number | null>(null);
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
    if (timerRef.current !== null) {
      window.clearInterval(timerRef.current);
      timerRef.current = null;
    }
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
    setPhase('loading');
    setAuthUrl('');
    setUserCode('');
    setMessage('正在向 Qoder 申请设备授权链接…');
    try {
      const data = await accountApi.start(r, undefined, undefined, undefined, expectedUid) as unknown as {
        state: string;
        authUrl: string;
        user_code?: string;
      };
      stateRef.current = data.state;
      setAuthUrl(data.authUrl || '');
      setUserCode(data.user_code || '');
      setPhase('waiting');
      setMessage('请在浏览器打开下方授权链接并完成登录确认');

      const tick = async () => {
        if (pollingRef.current || !stateRef.current) return;
        pollingRef.current = true;
        try {
          const res = await accountApi.poll(stateRef.current, r);
          const status = String(res.status);
          if (status === 'success') {
            stopPoll();
            setPhase('success');
            const name = res.nickname || res.uid || '';
            setMessage(`账号 ${name} 已成功接入！`);
            notify.ok('账号添加成功', name);
            notifyAdded();
            window.setTimeout(() => onOpenChangeRef.current(false), 1200);
          } else if (status === 'expired' || status === 'invalid' || status === 'error' || status === 'realm_mismatch' || status === 'account_mismatch') {
            stopPoll();
            setPhase('error');
            const detail = (res as {message?: string; error?: string}).message
              || (res as {error?: string}).error
              || '授权已过期或失败，请重新获取';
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
      notify.ok('PAT 账号导入成功', res.nickname || res.uid);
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
      notify.ok('本机凭证导入成功', item.nickname || item.uid || item.path);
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
      notify.ok(`已导入 ${res.imported?.length ?? 0} 个本机凭证`);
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
              ? `重新授权：${target.nickname || target.uid.slice(0, 8)}`
              : t('addAccount.title', {
                  realm:
                    mode === 'desktop'
                      ? (locale === 'en' ? 'Local scan' : '本机扫描')
                      : realm === 'global'
                        ? t('realm.global')
                        : t('realm.cn'),
                })}
          </DialogTitle>
          <DialogDescription>
            支持 Qoder OAuth 设备授权、Personal Access Token (PAT) 导入或扫描本机官方客户端凭证。
          </DialogDescription>
        </DialogHeader>
        <DialogBody className="space-y-4 px-5 pb-5">
          {!target && (
            <div className="flex flex-wrap items-center justify-between gap-2">
              <Tabs value={mode} onValueChange={(v) => setMode(v as 'oauth' | 'pat' | 'desktop')}>
                <TabsList className="rounded-full">
                  <TabsTrigger value="oauth" className="rounded-full text-xs">
                    <QrCode className="mr-1.5 h-3.5 w-3.5" />
                    OAuth 授权
                  </TabsTrigger>
                  <TabsTrigger value="pat" className="rounded-full text-xs">
                    <KeyRound className="mr-1.5 h-3.5 w-3.5" />
                    PAT 导入
                  </TabsTrigger>
                  <TabsTrigger value="desktop" className="rounded-full text-xs">
                    <Laptop className="mr-1.5 h-3.5 w-3.5" />
                    本机扫描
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
                    国内版
                  </button>
                  <button
                    type="button"
                    onClick={() => setSelectedRealm('global')}
                    className={`rounded-full px-2.5 py-1 transition-colors ${
                      realm === 'global' ? 'bg-background font-medium text-foreground shadow-xs' : 'text-muted-foreground'
                    }`}
                  >
                    国际版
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
                  <p className="text-xs text-muted-foreground">{message}</p>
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
                      <span className="text-[11px] text-muted-foreground">授权码</span>
                      <span className="font-mono text-sm font-semibold tracking-wider">{userCode}</span>
                      <CopyButton value={userCode} label="" className="h-6 w-6" />
                    </div>
                  )}
                  <p className="text-xs text-muted-foreground">{message}</p>
                  <div className="flex flex-wrap items-center justify-center gap-2">
                    {authUrl && (
                      <Button asChild size="sm" className="rounded-full">
                        <a href={authUrl} target="_blank" rel="noopener noreferrer">
                          <ExternalLink className="h-3.5 w-3.5" />
                          打开浏览器授权
                        </a>
                      </Button>
                    )}
                    {authUrl && <CopyButton value={authUrl} label="复制链接" className="h-8 rounded-full px-3 text-xs" />}
                    <Button variant="outline" size="sm" className="rounded-full" onClick={() => void startOAuth(realm, targetUid)}>
                      <RefreshCw className="h-3.5 w-3.5" />
                      重新获取
                    </Button>
                  </div>
                </>
              )}

              {phase === 'success' && (
                <div className="flex flex-col items-center gap-2 py-6">
                  <CheckCircle2 className="h-8 w-8 text-emerald-500" />
                  <p className="text-sm font-medium">{message}</p>
                </div>
              )}

              {phase === 'error' && (
                <div className="flex flex-col items-center gap-3 py-6">
                  <AlertTriangle className="h-7 w-7 text-amber-500" />
                  <p className="text-xs text-muted-foreground">{message}</p>
                  <Button variant="outline" size="sm" className="rounded-full" onClick={() => void startOAuth(realm, targetUid)}>
                    <RefreshCw className="h-3.5 w-3.5" />
                    重试
                  </Button>
                </div>
              )}
            </div>
          )}

          {mode === 'pat' && (
            <form onSubmit={submitPat} className="space-y-4 rounded-[20px] bg-muted p-4">
              <div className="space-y-1.5">
                <Label htmlFor="qoder-pat" className="text-xs text-muted-foreground">
                  Personal Access Token ({realm === 'global' ? '国际版 qoder.com' : '国内版 qoder.com.cn'})
                </Label>
                <div className="relative">
                  <Input
                    id="qoder-pat"
                    type={patVisible ? 'text' : 'password'}
                    value={pat}
                    onChange={(e) => setPat(e.target.value)}
                    placeholder="粘贴你的 Qoder PAT 令牌"
                    className="bg-background pr-9 font-mono text-xs"
                    autoComplete="off"
                    spellCheck={false}
                  />
                  <button
                    type="button"
                    onClick={() => setPatVisible((v) => !v)}
                    aria-label={patVisible ? '隐藏令牌' : '显示令牌'}
                    className="absolute inset-y-0 right-0 flex items-center px-2.5 text-muted-foreground hover:text-foreground"
                  >
                    {patVisible ? <EyeOff className="h-3.5 w-3.5" /> : <Eye className="h-3.5 w-3.5" />}
                  </button>
                </div>
              </div>
              <div className="flex justify-end">
                <Button type="submit" size="sm" className="rounded-full" disabled={patBusy || !pat.trim()}>
                  {patBusy && <Loader2 className="h-3.5 w-3.5 animate-spin" />}
                  导入 PAT 账号
                </Button>
              </div>
            </form>
          )}

          {mode === 'desktop' && (
            <div className="space-y-3 rounded-[20px] bg-muted p-4">
              <div className="flex items-center justify-between gap-2">
                <span className="text-xs text-muted-foreground">
                  扫描本机已登录的 Qoder 桌面端 / CLI 凭证
                </span>
                <div className="flex items-center gap-1.5">
                  <Button variant="outline" size="sm" className="h-7 rounded-full text-xs" onClick={() => void scanDesktop()} disabled={scanning}>
                    {scanning ? <Loader2 className="h-3 w-3 animate-spin" /> : <RefreshCw className="h-3 w-3" />}
                    重新扫描
                  </Button>
                  {detected.length > 0 && (
                    <Button size="sm" className="h-7 rounded-full text-xs" onClick={() => void importAllDesktop()} disabled={importingPath !== null}>
                      全部导入
                    </Button>
                  )}
                </div>
              </div>

              {scanning ? (
                <div className="flex items-center justify-center gap-2 py-8 text-xs text-muted-foreground">
                  <Loader2 className="h-4 w-4 animate-spin" />
                  正在扫描本机凭证…
                </div>
              ) : detected.length === 0 ? (
                <p className="py-6 text-center text-xs text-muted-foreground">
                  未在本机发现可用的 Qoder 官方客户端凭证。请先登录 Qoder 客户端，或改用 OAuth 授权。
                </p>
              ) : (
                <div className="max-h-60 space-y-2 overflow-y-auto">
                  {detected.map((item) => {
                    const inPool = item.uid ? poolUids.includes(item.uid) : false;
                    return (
                      <div key={item.path} className="flex items-center justify-between gap-2 rounded-xl bg-background px-3 py-2 text-xs">
                        <div className="min-w-0 flex-1">
                          <div className="flex items-center gap-1.5">
                            <span className="truncate font-medium">{item.nickname || item.uid?.slice(0, 8) || '未知账号'}</span>
                            <Badge variant="secondary" className="h-4 rounded-full px-1.5 text-[10px]">
                              {item.realm === 'intl' ? '国际版' : '国内版'}
                            </Badge>
                            {inPool && (
                              <Badge variant="outline" className="h-4 rounded-full px-1.5 text-[10px] text-emerald-500">
                                已在池中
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
                          {importingPath === item.path ? <Loader2 className="h-3 w-3 animate-spin" /> : inPool ? '更新' : '导入'}
                        </Button>
                      </div>
                    );
                  })}
                </div>
              )}
            </div>
          )}
        </DialogBody>
      </DialogContent>
    </Dialog>
  );
}
