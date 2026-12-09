'use client';

import type React from 'react';
import {ChevronLeft, ChevronRight, Coins, Plus, Search, Users} from 'lucide-react';
import {availabilityOf, disabledReasonText, isAccountBanned, rateLimitedModels} from '@/lib/account-status';
import type {SortKey} from '@/lib/account-list';
import {useI18n} from '@/lib/i18n/provider';
import {translateBackendMessage} from '@/lib/i18n/tasklog';
import type {Realm} from '@/lib/realm-context';
import type {Account, CreditsMeta} from '@/lib/types';
import {
  AccountAvatar,
  AccountCreditsCell,
  AccountExpiryCell,
  AccountModelLimitButton,
  AccountProxyCell,
  AccountSkipTasksBadge,
  AccountStatusBadge,
} from '@/components/common/accounts/AccountCells';
import {AccountRowActions} from '@/components/common/accounts/AccountRowActions';
import type {RunAccountAction} from '@/components/common/accounts/useAccountsPool';
import {EmptyState} from '@/components/common/layout/EmptyState';
import {SkeletonBar} from '@/components/common/states/SkeletonBar';
import {Button} from '@/components/ui/button';
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table';

export interface AccountsListViewProps {
  rows: Account[];
  page: number;
  pages: number;
  total: number;
  onPageChange: (page: number) => void;
  noAccountsAtAll: boolean;
  noAccountsInRealm: boolean;
  noMatch: boolean;
  realm: Realm;
  realmName: string;
  onSwitchRealm: (realm: Realm) => void;
  onClearFilters: () => void;
  onOpenAdd: () => void;
  isAdmin: boolean;
  groupId: number | null;
  hasCustomGroups: boolean;
  reloginHint: string;
  liveCredits: Record<string, number>;
  creditsMeta: Record<string, CreditsMeta>;
  proxyRoutes: string[] | null;
  hasProxyUi: boolean;
  busyFile: string | null;
  sort: SortKey;
  draggingUid: string | null;
  onDragPointerDown: (e: React.PointerEvent, a: Account) => void;
  onEditNote: (a: Account) => void;
  onCheckin: (file: string) => Promise<void>;
  onRunAction: RunAccountAction;
  onRefreshCredits: (file: string) => Promise<void>;
  onOpenCooling: (a: Account) => void;
  onOpenModelLimits: (a: Account) => void;
  onOpenMove: (a: Account) => void;
  onChangeProxy: (file: string, value: string) => Promise<void>;
}

/** 账号列表主体：移动端卡片 + 桌面固定列宽表格 + 三态空列表引导 + 条件分页条 */
export function AccountsListView({
  rows,
  page,
  pages,
  total,
  onPageChange,
  noAccountsAtAll,
  noAccountsInRealm,
  noMatch,
  realm,
  realmName,
  onSwitchRealm,
  onClearFilters,
  onOpenAdd,
  isAdmin,
  groupId,
  hasCustomGroups,
  reloginHint,
  liveCredits,
  creditsMeta,
  proxyRoutes,
  hasProxyUi,
  busyFile,
  sort,
  draggingUid,
  onDragPointerDown,
  onEditNote,
  onCheckin,
  onRunAction,
  onRefreshCredits,
  onOpenCooling,
  onOpenModelLimits,
  onOpenMove,
  onChangeProxy,
}: AccountsListViewProps) {
  const {t} = useI18n();

  return (
    <section className="overflow-hidden rounded-[20px] bg-muted">
      {/* 手机端：卡片列表 */}
      <div className="divide-y divide-border/40 md:hidden">
        {rows.map((a) => (
          <div key={a.file} className="space-y-2.5 px-3.5 py-3">
            <div className="flex items-center justify-between gap-2">
              <div className="flex min-w-0 items-center gap-2.5">
                <AccountAvatar account={a} />
                <div className="min-w-0">
                  <div
                    className={
                      'truncate text-sm font-medium ' + (a.is_expired ? 'text-muted-foreground' : '')
                    }
                  >
                    {a.nickname || t('accounts.unnamed')}
                  </div>
                  <div className="truncate font-mono text-[11px] text-muted-foreground">{a.uid}</div>
                  {a.note ? (
                    <div className="truncate text-[11px] text-muted-foreground" title={a.note}>
                      {t('accounts.noteLabel')}{a.note}
                    </div>
                  ) : null}
                </div>
              </div>
              <div className="flex flex-wrap items-center justify-end gap-1.5">
                <AccountSkipTasksBadge account={a} />
                <AccountStatusBadge account={a} isAdmin={isAdmin} reloginHint={reloginHint} />
                <AccountModelLimitButton account={a} onOpenLimits={onOpenModelLimits} />
              </div>
            </div>

            {availabilityOf(a) === 'disabled' && (a.disabled_reason || isAdmin) && (
              <div className="text-[11px] leading-4 text-rose-600 dark:text-rose-400">
                {a.disabled_reason
                  ? t('accounts.disabledReason', {reason: translateBackendMessage(disabledReasonText(a))})
                  : t('accounts.badgeDisabled')}
                {isAdmin && (
                  <span className="text-muted-foreground"> · {isAccountBanned(a) ? t('accounts.bannedHint') : reloginHint}</span>
                )}
              </div>
            )}

            <div className="flex items-center justify-between gap-3">
              <div className="flex shrink-0 items-center gap-1.5">
                <Coins className="h-3.5 w-3.5 text-muted-foreground" />
                <AccountCreditsCell account={a} liveCredits={liveCredits} creditsMeta={creditsMeta} />
              </div>
              <AccountExpiryCell account={a} />
            </div>

            {hasProxyUi && (
              <div className="flex items-center gap-2 text-xs">
                <span className="text-muted-foreground">{t('accounts.proxyLine')}</span>
                <AccountProxyCell
                  account={a}
                  isAdmin={isAdmin}
                  proxyRoutes={proxyRoutes}
                  busy={busyFile === a.file}
                  onChangeProxy={onChangeProxy}
                />
              </div>
            )}
            {isAdmin && (
              <AccountRowActions
                account={a}
                groupId={groupId}
                isAdmin={isAdmin}
                hasCustomGroups={hasCustomGroups}
                busy={busyFile === a.file}
                onEditNote={onEditNote}
                onCheckin={onCheckin}
                onRunAction={onRunAction}
                onRefreshCredits={onRefreshCredits}
                onOpenCooling={onOpenCooling}
                onOpenMove={onOpenMove}
              />
            )}
          </div>
        ))}
      </div>

      {/* 桌面端：固定列宽表格 */}
      <div className="hidden md:block">
        <Table className="table-fixed wb-first-left [&_td]:overflow-hidden">
          <TableHeader>
            <TableRow className="border-b border-border/60 hover:bg-transparent">
              <TableHead className="w-[15%] pl-4 text-[11px] text-muted-foreground">{t('accounts.colNickname')}</TableHead>
              <TableHead className="w-[12%] text-[11px] text-muted-foreground">UID</TableHead>
              <TableHead className="w-[12%] text-[11px] text-muted-foreground">{t('accounts.colStatus')}</TableHead>
              <TableHead className="w-[21%] text-[11px] text-muted-foreground">{t('metric.credits')}</TableHead>
              <TableHead className="w-[12%] text-[11px] text-muted-foreground">{t('accounts.colExpiry')}</TableHead>
              {hasProxyUi && <TableHead className="w-[10%] text-[11px] text-muted-foreground">{t('accounts.proxyLine')}</TableHead>}
              {isAdmin && <TableHead className="w-[330px] whitespace-nowrap pr-4 text-right text-[11px] text-muted-foreground">{t('accounts.colActions')}</TableHead>}
            </TableRow>
          </TableHeader>
          <TableBody>
            {rows.map((a) => (
              <TableRow
                key={a.file}
                data-uid={a.uid}
                className={'border-b border-border/40' + (draggingUid === a.uid
                  ? ' bg-primary/10 outline-2 -outline-offset-2 outline-primary/50' : '')}
              >
                <TableCell
                  className={'pl-4' + (isAdmin && sort === 'manual' ? ' cursor-grab' : '')}
                  onPointerDown={(e) => onDragPointerDown(e, a)}
                >
                  <div className="flex items-center gap-2.5">
                    <AccountAvatar account={a} />
                    <div className="min-w-0">
                      <div className={'truncate text-sm font-medium ' + (a.is_expired ? 'text-muted-foreground' : '')}>
                        {a.nickname || t('accounts.unnamed')}
                      </div>
                      {a.note ? (
                        <div className="truncate text-[11px] text-muted-foreground" title={a.note}>
                          {t('accounts.noteLabel')}{a.note}
                        </div>
                      ) : null}
                    </div>
                  </div>
                </TableCell>
                <TableCell className="font-mono text-xs text-muted-foreground">
                  <div className="truncate" title={a.uid}>{a.uid}</div>
                </TableCell>
                <TableCell>
                  <div className="flex flex-wrap items-center gap-1.5">
                    <AccountSkipTasksBadge account={a} />
                    <AccountStatusBadge account={a} isAdmin={isAdmin} reloginHint={reloginHint} />
                  </div>
                  {rateLimitedModels(a).length > 0 && (
                    <div className="mt-1 max-w-full">
                      <AccountModelLimitButton account={a} onOpenLimits={onOpenModelLimits} />
                    </div>
                  )}
                </TableCell>
                <TableCell>
                  <AccountCreditsCell account={a} liveCredits={liveCredits} creditsMeta={creditsMeta} />
                </TableCell>
                <TableCell>
                  <AccountExpiryCell account={a} />
                </TableCell>
                {hasProxyUi && (
                  <TableCell>
                    <AccountProxyCell
                      account={a}
                      isAdmin={isAdmin}
                      proxyRoutes={proxyRoutes}
                      busy={busyFile === a.file}
                      onChangeProxy={onChangeProxy}
                    />
                  </TableCell>
                )}
                {isAdmin && (
                  <TableCell className="whitespace-nowrap pr-4">
                    <AccountRowActions
                      account={a}
                      groupId={groupId}
                      isAdmin={isAdmin}
                      hasCustomGroups={hasCustomGroups}
                      busy={busyFile === a.file}
                      onEditNote={onEditNote}
                      onCheckin={onCheckin}
                      onRunAction={onRunAction}
                      onRefreshCredits={onRefreshCredits}
                      onOpenCooling={onOpenCooling}
                      onOpenMove={onOpenMove}
                    />
                  </TableCell>
                )}
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </div>

      {/* 三态空列表引导 */}
      {noAccountsAtAll ? (
        <EmptyState
          icon={Users}
          title={t('accounts.emptyTitle')}
          description={isAdmin ? t('accounts.emptyDescAdmin') : t('accounts.emptyDescViewer')}
          className="flex flex-col items-center justify-center py-16 text-center"
        >
          {isAdmin && (
            <Button className="mt-4 rounded-full" onClick={onOpenAdd}>
              <Plus />
              {t('accounts.addAccount')}
            </Button>
          )}
        </EmptyState>
      ) : noAccountsInRealm ? (
        <EmptyState
          icon={Users}
          title={t('accounts.emptyRealmTitle', {realm: realmName})}
          description={t('accounts.emptyRealmDesc')}
          className="flex flex-col items-center justify-center py-16 text-center"
        >
          <Button
            variant="outline"
            className="mt-4 rounded-full"
            onClick={() => onSwitchRealm(realm === 'global' ? 'cn' : 'global')}
          >
            {realm === 'global' ? t('realm.cn') : t('realm.global')}
          </Button>
        </EmptyState>
      ) : noMatch ? (
        <EmptyState
          icon={Search}
          title={t('accounts.noMatchTitle')}
          description={t('accounts.noMatchDesc')}
          className="flex flex-col items-center justify-center py-16 text-center"
        >
          <Button variant="outline" className="mt-4 rounded-full" onClick={onClearFilters}>
            {t('accounts.clearFilters')}
          </Button>
        </EmptyState>
      ) : null}

      {/* 页码条只在不止一页时出现 */}
      {pages > 1 && (
        <div className="flex items-center justify-between border-t border-border/40 px-4 py-3">
          <div className="text-[11px] text-muted-foreground">
            {t('accounts.pageInfo', {total, page, pages})}
          </div>
          <div className="flex gap-1">
            <Button
              variant="outline"
              size="icon"
              className="h-7 w-7 rounded-md"
              aria-label={t('common.previousPage')}
              disabled={page <= 1}
              onClick={() => onPageChange(page - 1)}
            >
              <ChevronLeft className="h-3.5 w-3.5" />
            </Button>
            <Button
              variant="outline"
              size="icon"
              className="h-7 w-7 rounded-md"
              aria-label={t('common.nextPage')}
              disabled={page >= pages}
              onClick={() => onPageChange(page + 1)}
            >
              <ChevronRight className="h-3.5 w-3.5" />
            </Button>
          </div>
        </div>
      )}
    </section>
  );
}

/** 首屏骨架：与真实列表逐块对应，避免与空态混淆 */
export function AccountsSkeleton() {
  return (
    <section className="overflow-hidden rounded-[20px] bg-muted">
      <div className="divide-y divide-border/40">
        {Array.from({length: 4}, (_, i) => (
          <div key={i} className="flex items-center gap-3 px-3.5 py-3 md:px-4">
            <SkeletonBar className="h-8 w-8 shrink-0 rounded-full" />
            <div className="min-w-0 flex-1 space-y-2">
              <SkeletonBar className="h-3.5 w-28 max-w-[40%]" />
              <SkeletonBar className="h-2.5 w-40 max-w-[60%]" />
            </div>
            <SkeletonBar className="hidden h-5 w-16 shrink-0 rounded-full sm:block" />
            <SkeletonBar className="hidden h-3.5 w-14 shrink-0 md:block" />
            <SkeletonBar className="h-3.5 w-12 shrink-0" />
          </div>
        ))}
      </div>
    </section>
  );
}
