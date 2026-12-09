'use client';

import dynamic from 'next/dynamic';
import Link from 'next/link';
import {useCallback, useEffect, useMemo, useState} from 'react';
import {
  CalendarCheck,
  ChevronRight,
  Coins,
  Plus,
  RefreshCw,
  ScanSearch,
  Trash2,
  TriangleAlert,
  Users,
} from 'lucide-react';
import type {Account} from '@/lib/types';
import {availabilityGroup, availabilityOf} from '@/lib/account-status';
import {
  groupCounts,
  matchesQuery,
  paginate,
  selectAccounts,
  type GroupFilter,
  type SortDirection,
  type SortKey,
} from '@/lib/account-list';
import {
  getAccountsSort,
  getAccountsSortDirection,
  setAccountsSort,
  setAccountsSortDirection,
} from '@/lib/display-prefs';
import {useAuth} from '@/lib/auth-context';
import {useRealm} from '@/lib/realm-context';
import {useI18n} from '@/lib/i18n/provider';
import {PageHeader} from '@/components/common/layout/PageHeader';
import {PageSectionTabs} from '@/components/common/layout/PageSectionTabs';
import {ConfirmDialog} from '@/components/common/layout/ConfirmDialog';
import {LoadError} from '@/components/common/states/LoadError';
import {UploadAccountsButton} from '@/components/common/accounts/UploadAccountsButton';
import {AccountRiskWarnings} from '@/components/common/accounts/AccountRiskWarnings';
import {useAccountsPool} from '@/components/common/accounts/useAccountsPool';
import {useAccountDragOrder} from '@/components/common/accounts/useAccountDragOrder';
import {
  AccountsToolbar,
  DEFAULT_PAGE_SIZE,
  PAGE_SIZE_STORAGE_KEY,
  isPageSize,
  type PageSize,
} from '@/components/common/accounts/AccountsToolbar';
import {AccountsListView, AccountsSkeleton} from '@/components/common/accounts/AccountsListView';
import {Button} from '@/components/ui/button';

const AddAccountDialog = dynamic(
  () => import('@/components/common/accounts/AddAccountDialog').then((m) => m.AddAccountDialog),
  {ssr: false},
);
const AccountNoteDialog = dynamic(
  () => import('@/components/common/accounts/AccountNoteDialog').then((m) => m.AccountNoteDialog),
  {ssr: false},
);
const MoveAccountDialog = dynamic(
  () => import('@/components/common/accounts/MoveAccountDialog').then((m) => m.MoveAccountDialog),
  {ssr: false},
);
const UpstreamFormDialog = dynamic(
  () => import('@/components/common/upstreams/UpstreamFormDialog').then((m) => m.UpstreamFormDialog),
  {ssr: false},
);
const AccountCoolingDialog = dynamic(
  () => import('@/components/common/accounts/AccountCoolingDialog').then((m) => m.AccountCoolingDialog),
  {ssr: false},
);
const AccountModelLimitsDialog = dynamic(
  () => import('@/components/common/accounts/AccountModelLimitsDialog').then((m) => m.AccountModelLimitsDialog),
  {ssr: false},
);
const ReloginQueueDialog = dynamic(
  () => import('@/components/common/accounts/ReloginQueue').then((m) => m.ReloginQueueDialog),
  {ssr: false},
);
const ModelProbeDialog = dynamic(
  () => import('@/components/common/accounts/ModelProbeDialog').then((m) => m.ModelProbeDialog),
  {ssr: false},
);

type ActiveDialog =
  | {kind: 'add'}
  | {kind: 'queue'}
  | {kind: 'probe'}
  | {kind: 'group'}
  | {kind: 'note'; account: Account}
  | {kind: 'cooling'; account: Account}
  | {kind: 'modelLimits'; account: Account}
  | {kind: 'move'; account: Account}
  | null;

/** 模块级稳定引用，避免 useMemo 每帧重算 */
const groupOf = (a: Account) => availabilityGroup(availabilityOf(a));

export default function AccountsPage() {
  const {realm, setRealm, label: realmName} = useRealm();
  const {t} = useI18n();
  const {isAdmin} = useAuth();

  const [activeDialog, setActiveDialog] = useState<ActiveDialog>(null);
  const [q, setQ] = useState('');
  const [statusGroup, setStatusGroup] = useState<GroupFilter>('all');
  const [sort, setSort] = useState<SortKey>('default');
  const [sortDirection, setSortDirection] = useState<SortDirection>('asc');
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState<PageSize>(DEFAULT_PAGE_SIZE);

  // 首帧按默认值渲染、挂载后再读本地偏好，避免静态导出 / SSR hydration 不一致
  useEffect(() => {
    setSort(getAccountsSort());
    setSortDirection(getAccountsSortDirection());
    try {
      const raw = Number(window.localStorage.getItem(PAGE_SIZE_STORAGE_KEY));
      if (isPageSize(raw)) setPageSize(raw);
    } catch { /* 隐私模式 / localStorage 被禁用：保持默认 */ }
  }, []);

  const pool = useAccountsPool(realm, isAdmin);
  const enterManualSort = useCallback(() => setSort('manual'), []);
  const {manualOrder, draggingUid, handleDragPointerDown} = useAccountDragOrder({
    groupId: pool.groupId,
    isAdmin,
    visible: pool.visible,
    onEnterManualSort: enterManualSort,
  });

  const counts = useMemo(
    () => groupCounts(pool.visible.filter((a) => matchesQuery(a, q)), groupOf),
    [pool.visible, q],
  );

  const filtered = useMemo(
    () =>
      selectAccounts(pool.visible, {q, group: statusGroup, sort, direction: sortDirection}, {
        groupOf,
        creditOf: (a) => pool.liveCredits[a.uid] ?? a.credits ?? null,
        orderRank: (a) => {
          const i = manualOrder.indexOf(a.uid);
          return i < 0 ? null : i;
        },
      }),
    [pool.visible, q, statusGroup, sort, sortDirection, pool.liveCredits, manualOrder],
  );

  const paged = useMemo(
    () => paginate(filtered, page, pageSize),
    [filtered, page, pageSize],
  );

  // 渲染期纠正越界页码，避免删号或改筛选后闪出一帧空表
  if (paged.page !== page) setPage(paged.page);

  const noAccountsAtAll = pool.merged.length === 0;
  const noAccountsInRealm = !noAccountsAtAll && pool.visible.length === 0;
  const noMatch = pool.visible.length > 0 && filtered.length === 0;
  const hasCustomGroups = pool.groups.some((g) => !g.is_default && g.id != null);

  const closeDialog = useCallback(() => setActiveDialog(null), []);

  const chooseSort = useCallback((v: SortKey) => {
    const dir: SortDirection = v === 'added' ? 'desc' : 'asc';
    setSort(v);
    setSortDirection(dir);
    setPage(1);
    setAccountsSort(v);
    setAccountsSortDirection(dir);
  }, []);

  const toggleSortDirection = useCallback(() => {
    const next: SortDirection = sortDirection === 'asc' ? 'desc' : 'asc';
    setSortDirection(next);
    setAccountsSortDirection(next);
    setPage(1);
  }, [sortDirection]);

  const changePageSize = useCallback((next: PageSize) => {
    setPageSize(next);
    setPage(1);
    try {
      window.localStorage.setItem(PAGE_SIZE_STORAGE_KEY, String(next));
    } catch { /* 写不进去只影响下次打开时的默认值 */ }
  }, []);

  const clearListFilters = useCallback(() => {
    setQ('');
    setStatusGroup('all');
    setSort('default');
    setSortDirection('asc');
    setAccountsSort('default');
    setAccountsSortDirection('asc');
    setPage(1);
  }, []);

  return (
    <div className="flex flex-col gap-4 md:gap-6" aria-busy={pool.isRefreshing}>
      <PageHeader
        stacked
        title={t('accounts.title')}
        description={realm === 'global' ? t('accounts.descGlobal') : t('accounts.descCn')}
        actions={
          <>
            {isAdmin && (
              <Button
                size="sm"
                variant="outline"
                className="rounded-full"
                onClick={pool.refreshCredits}
                disabled={pool.creditsBusy || !pool.visible.length}
                title={t('accounts.refreshCreditsTitle')}
              >
                <Coins className={pool.creditsBusy ? 'animate-pulse' : ''} />
                <span className="hidden sm:inline">{t('accounts.refreshCredits')}</span>
                <span className="sm:hidden">{t('accounts.creditsShort')}</span>
              </Button>
            )}
            {isAdmin && (
              <Button
                size="sm"
                variant="outline"
                className="rounded-full"
                onClick={pool.refreshAllTokens}
                disabled={pool.refreshTokensBusy || !pool.visible.length}
                title={t('accounts.refreshTokensTitle')}
              >
                <RefreshCw className={pool.refreshTokensBusy ? 'animate-spin' : ''} />
                <span className="hidden sm:inline">{t('accounts.refreshTokens')}</span>
                <span className="sm:hidden">{t('accounts.refreshTokensShort')}</span>
              </Button>
            )}
            {isAdmin && (
              <Button
                size="sm"
                variant="outline"
                className="rounded-full"
                onClick={() => setActiveDialog({kind: 'probe'})}
                disabled={!pool.visible.length}
                title={t('accounts.probeTitle')}
              >
                <ScanSearch />
                <span className="hidden sm:inline">{t('accounts.probeShort')}</span>
                <span className="sm:hidden">{t('accounts.probeShort')}</span>
              </Button>
            )}
            {isAdmin && (
              <Button
                size="sm"
                variant="outline"
                className="rounded-full"
                onClick={pool.checkinAll}
                disabled={pool.checkinAllBusy || pool.pendingCheckin === 0}
                title={
                  pool.pendingCheckin === 0
                    ? t('accounts.checkinAllNoneTitle')
                    : t('accounts.checkinAllTitle', {n: pool.pendingCheckin})
                }
              >
                <CalendarCheck className={pool.checkinAllBusy ? 'animate-pulse' : ''} />
                {pool.pendingCheckin === 0 ? t('accounts.checkinAllNone') : t('accounts.checkinAll')}
                {pool.pendingCheckin > 0 && (
                  <span className="tabular-nums opacity-70">{pool.pendingCheckin}</span>
                )}
              </Button>
            )}
            {isAdmin && (
              <span className="relative inline-flex">
                <Button
                  size="sm"
                  variant="outline"
                  className="rounded-full"
                  onClick={() => setActiveDialog({kind: 'queue'})}
                  title={t('accounts.reloginQueueTitleTip')}
                >
                  <Users className="h-3.5 w-3.5" />
                  <span>{t('accounts.reloginQueueTitle')}</span>
                  {pool.blockedCount > 0 && (
                    <span className="tabular-nums font-semibold opacity-80">{pool.blockedCount}</span>
                  )}
                </Button>
                {pool.blockedCount > 0 && (
                  <span className="pointer-events-none absolute -right-1.5 -top-1.5 z-10 rounded-full bg-red-500 px-1.5 py-0.5 text-[10px] font-bold leading-none text-white">
                    NEW
                  </span>
                )}
              </span>
            )}
            {isAdmin && (
              <UploadAccountsButton upstreamId={pool.groupId} groups={pool.groups} onSuccess={pool.reloadAll} />
            )}
            {isAdmin && (
              <Button size="sm" className="rounded-full" onClick={() => setActiveDialog({kind: 'add'})}>
                <Plus />
                {t('accounts.addAccount')}
              </Button>
            )}
          </>
        }
      />

      <PageSectionTabs />
      <AccountRiskWarnings upstreamId={pool.groupId} activeOnly />

      {hasCustomGroups && (
        <div className="flex flex-wrap items-center gap-2">
          <Button
            variant={pool.groupId == null ? 'default' : 'outline'}
            size="sm"
            className="rounded-full"
            onClick={() => pool.setGroupId(null)}
          >
            {t('accounts.groupDefault')}
          </Button>
          {pool.groups
            .filter((g) => !g.is_default && g.id != null)
            .map((g) => (
              <Button
                key={g.id}
                variant={pool.groupId === g.id ? 'default' : 'outline'}
                size="sm"
                className="rounded-full"
                onClick={() => pool.setGroupId(g.id as number)}
              >
                {g.name}
                {!g.enabled ? t('accounts.groupDisabledSuffix') : ''}
              </Button>
            ))}
          {isAdmin && (
            <Button
              variant="ghost"
              size="sm"
              className="rounded-full"
              onClick={() => setActiveDialog({kind: 'group'})}
            >
              <Plus className="h-3.5 w-3.5" />
              {t('accounts.groupAdd')}
            </Button>
          )}
          {isAdmin && pool.groupId != null && (
            <ConfirmDialog
              title={t('accounts.groupDeleteTitle', {name: pool.groupInfo?.name || ''})}
              description={t('accounts.groupDeleteDesc')}
              confirmText={t('accounts.groupDelete')}
              destructive
              onConfirm={() => pool.deleteGroup()}
              trigger={
                <Button variant="ghost" size="sm" className="rounded-full text-destructive">
                  <Trash2 className="h-3.5 w-3.5" />
                  {t('accounts.groupDelete')}
                </Button>
              }
            />
          )}
        </div>
      )}
      {pool.groupInfo && !pool.groupInfo.manageable && pool.groupId != null && (
        <p className="px-1 text-[11px] leading-4 text-muted-foreground">
          {t('accounts.groupNoDir', {name: pool.groupInfo.name})}
        </p>
      )}

      {pool.sharedInstance && (
        <div className="flex items-start gap-2.5 rounded-2xl bg-amber-500/10 px-3.5 py-3 ring-1 ring-amber-500/20">
          <TriangleAlert className="mt-0.5 h-4 w-4 shrink-0 text-amber-600" />
          <div className="min-w-0 space-y-1">
            <div className="text-xs font-medium">{t('accounts.sharedInstanceTitle')}</div>
            <p className="text-[11px] leading-4 text-muted-foreground">
              {t('accounts.sharedInstanceHint')}
            </p>
            <Link href="/settings" className="inline-block text-[11px] text-blue-500 hover:underline">
              {t('accounts.sharedInstanceAction')}
            </Link>
          </div>
        </div>
      )}

      {pool.poolRefreshFailed && (
        <LoadError message={t('accounts.refreshFailed')} onRetry={pool.reload} />
      )}
      {pool.upstreamFailed && (
        <LoadError message={t('accounts.upstreamStatusFailed')} onRetry={pool.reloadPoolStatus} />
      )}
      {pool.groupsFailed && (
        <LoadError message={t('accounts.groupsFailed')} onRetry={pool.reloadGroupList} />
      )}
      {pool.creditsFailed && (
        <LoadError message={t('accounts.creditsAutoFailed')} onRetry={pool.refreshCredits} />
      )}

      {(pool.isInitialFailed || pool.isInitialLoading) && (
        pool.isInitialFailed
          ? <LoadError variant="page" onRetry={pool.reload} />
          : <AccountsSkeleton />
      )}

      {pool.accounts && (
        <AccountsToolbar
          query={q}
          onQueryChange={(value) => { setQ(value); setPage(1); }}
          statusGroup={statusGroup}
          onStatusGroupChange={(group) => { setStatusGroup(group); setPage(1); }}
          counts={counts}
          sort={sort}
          sortDirection={sortDirection}
          onSortChange={chooseSort}
          onToggleSortDirection={toggleSortDirection}
          pageSize={pageSize}
          onPageSizeChange={changePageSize}
        />
      )}

      {pool.accounts && (
        <AccountsListView
          rows={paged.rows}
          page={paged.page}
          pages={paged.pages}
          total={paged.total}
          onPageChange={setPage}
          noAccountsAtAll={noAccountsAtAll}
          noAccountsInRealm={noAccountsInRealm}
          noMatch={noMatch}
          realm={realm}
          realmName={realmName}
          onSwitchRealm={setRealm}
          onClearFilters={clearListFilters}
          onOpenAdd={() => setActiveDialog({kind: 'add'})}
          isAdmin={isAdmin}
          groupId={pool.groupId}
          hasCustomGroups={hasCustomGroups}
          reloginHint={pool.reloginHint}
          liveCredits={pool.liveCredits}
          creditsMeta={pool.creditsMeta}
          proxyRoutes={pool.proxyRoutes}
          hasProxyUi={pool.hasProxyUi}
          busyFile={pool.busyFile}
          sort={sort}
          draggingUid={draggingUid}
          onDragPointerDown={handleDragPointerDown}
          onEditNote={(account) => setActiveDialog({kind: 'note', account})}
          onCheckin={pool.runCheckinOne}
          onRunAction={pool.runAccountAction}
          onRefreshCredits={pool.refreshOneCredits}
          onOpenCooling={(account) => setActiveDialog({kind: 'cooling', account})}
          onOpenModelLimits={(account) => setActiveDialog({kind: 'modelLimits', account})}
          onOpenMove={(account) => setActiveDialog({kind: 'move', account})}
          onChangeProxy={pool.setAccountProxy}
        />
      )}

      <div className="flex flex-wrap items-center gap-2 px-1 text-[11px] text-muted-foreground">
        <span>{t('accounts.movedTo')}</span>
        <Link href="/tasks" className="inline-flex items-center gap-1 rounded-full bg-muted px-2.5 py-1 font-medium text-foreground transition-colors hover:bg-muted/70">
          {t('nav.tasks')}
          <ChevronRight className="h-3 w-3" />
        </Link>
      </div>

      {activeDialog?.kind === 'add' && (
        <AddAccountDialog
          open
          onOpenChange={(open) => { if (!open) closeDialog(); }}
          onSuccess={pool.handleLoginSuccess}
          upstreamId={pool.groupId}
        />
      )}
      {activeDialog?.kind === 'queue' && (
        <ReloginQueueDialog
          open
          onOpenChange={(open) => { if (!open) closeDialog(); }}
          accounts={pool.visible}
          upstreamId={pool.groupId}
          onSuccess={pool.handleLoginSuccess}
          adminApiEnabled={pool.adminApiEnabled}
        />
      )}
      {activeDialog?.kind === 'move' && (
        <MoveAccountDialog
          account={activeDialog.account}
          open
          onOpenChange={(open) => { if (!open) closeDialog(); }}
          groups={pool.groups}
          fromGroupId={pool.groupId}
          onMoved={pool.reloadAll}
        />
      )}
      {activeDialog?.kind === 'group' && (
        <UpstreamFormDialog
          open
          onOpenChange={(open) => { if (!open) closeDialog(); }}
          editing={null}
          defaultUpstream={pool.groups.find((g) => g.is_default) ?? null}
          simple
          onSaved={(item) => {
            if (item && item.id != null) pool.setGroupId(item.id);
            void pool.reloadGroupList();
          }}
        />
      )}
      {activeDialog?.kind === 'note' && (
        <AccountNoteDialog
          account={activeDialog.account}
          open
          onOpenChange={(open) => { if (!open) closeDialog(); }}
          onSaved={pool.reloadAll}
          upstreamId={pool.groupId}
        />
      )}
      {activeDialog?.kind === 'cooling' && (
        <AccountCoolingDialog
          account={activeDialog.account}
          open
          onOpenChange={(open) => { if (!open) closeDialog(); }}
          onSuccess={pool.reloadAll}
          upstreamId={pool.groupId}
        />
      )}
      {activeDialog?.kind === 'modelLimits' && (
        <AccountModelLimitsDialog
          account={activeDialog.account}
          open
          onOpenChange={(open) => { if (!open) closeDialog(); }}
        />
      )}
      {activeDialog?.kind === 'probe' && (
        <ModelProbeDialog
          open
          onOpenChange={(open) => { if (!open) closeDialog(); }}
          accounts={pool.visible}
          upstreamId={pool.groupId}
          realm={realm}
          onFinished={pool.reloadAll}
        />
      )}
    </div>
  );
}
