'use client';

import {useEffect, useState} from 'react';
import Link from 'next/link';
import {
  FolderGit2,
  LogOut as LogOutIcon,
  MessageCircleIcon,
  Move as MoveIcon,
  Pin as PinIcon,
  ShieldAlert as ShieldAlertIcon,
  Users,
} from 'lucide-react';
import packageJson from '../../../package.json';
import {useThemeUtils} from '@/hooks/use-theme-utils';
import {useAuth} from '@/lib/auth-context';
import {accountApi, authApi, errText, systemApi} from '@/lib/api';
import {useT} from '@/lib/i18n/provider';
import {notify} from '@/lib/toast';
import {CountingNumber} from '@/components/animate-ui/text/counting-number';
import {Button} from '@/components/ui/button';
import {Badge} from '@/components/ui/badge';
import {Separator} from '@/components/ui/separator';
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from '@/components/animate-ui/radix/dialog';
import {Avatar, AvatarFallback} from '@/components/ui/avatar';
import {ConfirmDialog} from '@/components/common/layout/ConfirmDialog';
import type {DockMode} from '@/components/common/layout/useDockPosition';

const BUILD_TIME = process.env.NEXT_PUBLIC_BUILD_TIME || '';

export interface ProfileDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  mounted: boolean;
  dockMode: DockMode;
  onToggleDockMode: () => void;
}

/** 个人信息、会话注销、账号池计数、主题/底栏偏好与版本关于弹窗（按需懒加载） */
export function ProfileDialog({
  open,
  onOpenChange,
  mounted,
  dockMode,
  onToggleDockMode,
}: ProfileDialogProps) {
  const themeUtils = useThemeUtils();
  const {me, logout} = useAuth();
  const t = useT();
  const [accountCount, setAccountCount] = useState<number | null>(null);
  const [runtimeVersion, setRuntimeVersion] = useState<string | null>(null);

  useEffect(() => {
    if (!open) return;
    let alive = true;
    systemApi
      .versions()
      .then((v) => {
        if (alive && v?.manager) setRuntimeVersion(v.manager);
      })
      .catch(() => {
        /* 未登录/网络异常：保留 package.json 回退值 */
      });
    return () => {
      alive = false;
    };
  }, [open]);

  useEffect(() => {
    if (!open) return;
    let alive = true;
    const fetchCount = async () => {
      try {
        const data = await accountApi.list();
        if (alive) setAccountCount(data.total);
      } catch {
        if (alive) setAccountCount(null);
      }
    };
    void fetchCount();
    window.addEventListener('workbuddy-manager:accounts-changed', fetchCount);
    return () => {
      alive = false;
      window.removeEventListener('workbuddy-manager:accounts-changed', fetchCount);
    };
  }, [open]);

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        showCloseButton
        className="max-w-[520px]"
        onOpenAutoFocus={(event) => {
          // 阻止自动聚焦到「退出登录」，避免焦点圈导致误触
          event.preventDefault();
        }}
      >
        <DialogHeader>
          <DialogTitle>{t('profile.title')}</DialogTitle>
          <DialogDescription>
            {t('profile.desc')}
          </DialogDescription>
        </DialogHeader>
        <DialogBody className="max-h-[min(72vh,560px)]">
          <div className="space-y-5 px-5 pb-4">
            {me && (
              <div className="space-y-4">
                <div className="flex items-start justify-between gap-3">
                  <div className="flex min-w-0 items-center gap-3">
                    <Avatar className="size-12 rounded-full">
                      <AvatarFallback className="bg-muted text-sm font-semibold text-foreground">
                        {me.username?.slice(0, 2).toUpperCase() || 'U'}
                      </AvatarFallback>
                    </Avatar>
                    <div className="min-w-0">
                      <div className="truncate text-[15px] font-semibold text-foreground">
                        {me.username}
                      </div>
                      <div className="truncate text-xs text-muted-foreground">
                        qoder2api
                      </div>
                      <div className="mt-2 flex flex-wrap items-center gap-1.5">
                        <Badge variant="secondary" className="h-5 rounded-full px-2 text-[10px]">
                          {me.role === 'admin' ? t('profile.roleAdmin') : t('profile.roleViewer')}
                        </Badge>
                      </div>
                    </div>
                  </div>
                  <ConfirmDialog
                    title={t('profile.logoutTitle')}
                    description={t('profile.logoutDesc')}
                    confirmText={t('profile.logout')}
                    destructive
                    onConfirm={() => { void logout(); }}
                    trigger={
                      <Button
                        variant="ghost"
                        size="sm"
                        className="h-8 shrink-0 rounded-full text-muted-foreground hover:text-red-600"
                      >
                        <LogOutIcon className="size-3.5" />
                        {t('profile.logout')}
                      </Button>
                    }
                  />
                </div>

                <div className="mt-2 flex justify-end">
                  <ConfirmDialog
                    title={t('profile.revokeTitle')}
                    description={t('profile.revokeDesc')}
                    confirmText={t('profile.revoke')}
                    destructive
                    onConfirm={async () => {
                      try {
                        await authApi.revokeSessions();
                        notify.ok(t('profile.revoked'));
                        // 服务端已失效所有会话（含本机），跳过二次 /api/logout 避免触发 401 误报过期
                        onOpenChange(false);
                        void logout({skipServer: true});
                      } catch (e) {
                        notify.err(errText(e));
                      }
                    }}
                    trigger={
                      <Button
                        variant="ghost"
                        size="sm"
                        className="h-8 shrink-0 rounded-full text-muted-foreground hover:text-amber-600"
                        title={t('profile.revokeHint')}
                      >
                        <ShieldAlertIcon className="size-3.5" />
                        {t('profile.revoke')}
                      </Button>
                    }
                  />
                </div>

                <Separator />

                <div className="space-y-2">
                  <div className="text-[11px] font-medium text-muted-foreground">{t('profile.poolOverview')}</div>
                  <div className="flex flex-wrap items-center gap-2">
                    <div className="inline-flex items-center gap-2 rounded-full bg-muted px-3 py-2">
                      <Users className="size-3.5 text-foreground/60" />
                      <span className="text-xs font-medium text-foreground">{t('profile.managedAccounts')}</span>
                      <span className="text-xs font-semibold tabular-nums text-foreground">
                        {accountCount === null ? (
                          '—'
                        ) : (
                          <CountingNumber
                            number={accountCount}
                            fromNumber={0}
                            transition={{stiffness: 200, damping: 25}}
                          />
                        )}
                      </span>
                    </div>
                  </div>
                </div>

                {mounted && (
                  <div className="space-y-2">
                    <div className="text-[11px] font-medium text-muted-foreground">{t('profile.systemSettings')}</div>
                    <div className="flex flex-wrap items-center gap-2">
                      <button
                        type="button"
                        onClick={themeUtils.toggle}
                        className="inline-flex items-center gap-2 rounded-full bg-muted px-3 py-2 transition-colors hover:bg-muted/80"
                      >
                        <div className="flex items-center gap-2">
                          {themeUtils.getIcon('size-3.5 text-foreground/60')}
                          <span className="text-xs font-medium text-foreground">
                            {themeUtils.select({
                              light: t('theme.light'),
                              dark: t('theme.dark'),
                              system: themeUtils.selectSystem({
                                light: t('theme.light'),
                                dark: t('theme.dark'),
                              }),
                              default: t('theme.light'),
                            })}
                          </span>
                        </div>
                      </button>

                      <button
                        type="button"
                        data-slot="dock-mode-toggle"
                        aria-label={t('profile.dockLabel')}
                        title={t('profile.dockLabel')}
                        onClick={onToggleDockMode}
                        className="inline-flex items-center gap-2 rounded-full bg-muted px-3 py-2 transition-colors hover:bg-muted/80"
                      >
                        <div className="flex items-center gap-2">
                          {dockMode === 'pinned' ? (
                            <PinIcon className="size-3.5 text-foreground/60" />
                          ) : (
                            <MoveIcon className="size-3.5 text-foreground/60" />
                          )}
                          <span className="text-xs font-medium text-foreground">
                            {dockMode === 'pinned' ? t('profile.dockPinned') : t('profile.dockFloating')}
                          </span>
                        </div>
                      </button>
                    </div>
                  </div>
                )}
              </div>
            )}

            <div className="space-y-2">
              <div className="text-[11px] font-medium text-muted-foreground">{t('profile.quickLinks')}</div>
              <div className="flex flex-wrap items-center gap-2">
                <Link
                  href="https://github.com/winter-maple/qoder2api"
                  target="_blank"
                  rel="noopener noreferrer"
                  className="inline-flex items-center gap-2 rounded-full bg-muted px-3 py-2 transition-colors hover:bg-muted/80"
                >
                  <div className="flex items-center gap-2">
                    <FolderGit2 className="size-3.5 text-foreground/60" />
                    <span className="text-xs font-medium text-foreground">qoder2api</span>
                  </div>
                </Link>
                <Link
                  href="/settings"
                  className="inline-flex items-center gap-2 rounded-full bg-muted px-3 py-2 transition-colors hover:bg-muted/80"
                >
                  <div className="flex items-center gap-2">
                    <MessageCircleIcon className="size-3.5 text-foreground/60" />
                    <span className="text-xs font-medium text-foreground">{t('profile.help')}</span>
                  </div>
                </Link>
              </div>
            </div>

            <Separator />

            <div className="space-y-2">
              <div className="text-xs font-medium">{t('profile.about')}</div>
              <div className="space-y-1.5">
                <div className="text-[11px] font-light text-muted-foreground">
                  {runtimeVersion
                    ? `Version ${runtimeVersion}`
                    : `Version ${packageJson.version}${t('profile.versionFallback')}`}
                  {BUILD_TIME ? `, Build At ${BUILD_TIME}` : ''}
                </div>
                <div className="text-[11px] font-light leading-5 text-muted-foreground">
                  {t('profile.aboutDesc')}
                </div>
              </div>
            </div>
          </div>
        </DialogBody>
      </DialogContent>
    </Dialog>
  );
}
