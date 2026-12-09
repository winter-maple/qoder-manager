'use client';

import {useCallback, useState} from 'react';
import {
  Bell,
  FileText,
  Info,
  Power,
  Server,
  Settings as SettingsIcon,
  Shuffle,
} from 'lucide-react';
import {usePathname} from 'next/navigation';
import {notify} from '@/lib/toast';
import {useI18n} from '@/lib/i18n/provider';
import {RichText} from '@/lib/i18n/rich-text';
import {translateBackendMessage} from '@/lib/i18n/tasklog';
import {proxyApi, qoderApi, systemApi, errText} from '@/lib/api';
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
import {GatewayCoreCard} from '@/components/common/settings/GatewayCoreCard';
import {OutboundProxyCard} from '@/components/common/settings/OutboundProxyCard';
import {QueueDiagCard} from '@/components/common/settings/QueueDiagCard';
import {BannedModelsCard} from '@/components/common/settings/BannedModelsCard';
import {ChangePasswordCard} from '@/components/common/settings/ChangePasswordCard';
import {PricingPanel} from '@/components/common/settings/PricingPanel';
import {RoutingStrategyCard} from '@/components/common/settings/RoutingStrategyCard';
import {ChangelogPanel} from '@/components/common/settings/ChangelogPanel';
import {SystemUpdateCard} from '@/components/common/settings/SystemUpdateCard';
import {WebhookAlertsPanel} from '@/components/common/settings/WebhookAlertsPanel';
import {Button} from '@/components/ui/button';
import {Tabs, TabsContent} from '@/components/ui/tabs';

const TAB_ICONS: Record<SettingsTab, React.ReactNode> = {
  upstream: <Server className="h-3.5 w-3.5" />,
  models: <Shuffle className="h-3.5 w-3.5" />,
  alerts: <Bell className="h-3.5 w-3.5" />,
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
  }, [], [], {cacheKey: 'settings:main'});

  const rawCfg = values.qoder as Record<string, unknown> | undefined;
  const cfg = rawCfg ?? {};
  const [freshUpdate, setFreshUpdate] = useState<typeof values.update | null>(null);
  const [checkingUpdate, setCheckingUpdate] = useState(false);
  const updateInfo = freshUpdate ?? values.update;

  const handleCheckUpdate = useCallback(async () => {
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
  }, [cfg.version, t]);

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
            <GatewayCoreCard rawCfg={rawCfg} isInitialLoading={isInitialLoading} onSaved={reload} />
            <RoutingStrategyCard />
            <OutboundProxyCard proxyCfg={values.proxy} isInitialLoading={isInitialLoading} onSaved={reload} />
            <QueueDiagCard defaultRealm={String(cfg.current_realm || 'cn')} />
          </TabsContent>

          {/* 2. 模型封禁与参考价目 */}
          <TabsContent value="models" className="space-y-4">
            <BannedModelsCard rawCfg={rawCfg} isInitialLoading={isInitialLoading} onSaved={reload} />
            <PricingPanel />
          </TabsContent>

          {/* 3. 告警通知（Webhook） */}
          <TabsContent value="alerts">
            <WebhookAlertsPanel />
          </TabsContent>

          {/* 4. 系统、密码与版本检查 */}
          <TabsContent value="system" className="space-y-4">
            <ChangePasswordCard />

            <section className="space-y-3 rounded-[20px] bg-muted p-5">
              <SystemUpdateCard
                currentVersion={String(cfg.version || '')}
                updateInfo={updateInfo}
                checkingUpdate={checkingUpdate}
                onCheckUpdate={handleCheckUpdate}
                onVersionRefreshed={reload}
              />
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

          {/* 5. 更新日志 */}
          <TabsContent value="changelog">
            <ChangelogPanel />
          </TabsContent>

          {/* 6. 关于 */}
          <TabsContent value="about">
            <section className="space-y-3 rounded-[20px] bg-muted p-5 text-xs leading-6 text-muted-foreground">
              <h2 className="text-sm font-medium text-foreground">{t('settings.aboutTitle')}</h2>
              <p>
                <RichText text={t('settings.aboutBody')} />
              </p>
              <div className="flex flex-wrap gap-2 pt-2">
                <Button variant="outline" size="sm" className="rounded-full" asChild>
                  <a href="https://github.com/winter-maple/qoder2api" target="_blank" rel="noreferrer">
                    {t('settings.githubRepo')}
                  </a>
                </Button>
                <Button variant="outline" size="sm" className="rounded-full" asChild>
                  <a href="https://github.com/winter-maple/qoder2api/releases" target="_blank" rel="noreferrer">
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
