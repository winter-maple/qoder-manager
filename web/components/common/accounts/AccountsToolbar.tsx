'use client';

import {ArrowDown, ArrowUp, ArrowUpDown, Coins, Search} from 'lucide-react';
import {AVAILABILITY_GROUPS, availabilityGroupLabelKey} from '@/lib/account-status';
import type {GroupFilter, SortDirection, SortKey} from '@/lib/account-list';
import {useI18n} from '@/lib/i18n/provider';
import {Button} from '@/components/ui/button';
import {Input} from '@/components/ui/input';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';

/**
 * 一页显示多少个账号（阅读偏好，写入 localStorage）。
 * 20 是历史默认值；白名单校验防脏数据导致 NaN 页数。
 */
export const PAGE_SIZE_OPTIONS = [20, 25, 50, 100] as const;
export type PageSize = (typeof PAGE_SIZE_OPTIONS)[number];
export const DEFAULT_PAGE_SIZE: PageSize = PAGE_SIZE_OPTIONS[0];
export const PAGE_SIZE_STORAGE_KEY = 'wb.accounts.page-size';

export const isPageSize = (v: unknown): v is PageSize =>
  PAGE_SIZE_OPTIONS.includes(v as PageSize);

export interface AccountsToolbarProps {
  query: string;
  onQueryChange: (value: string) => void;
  statusGroup: GroupFilter;
  onStatusGroupChange: (group: GroupFilter) => void;
  counts: Record<GroupFilter, number>;
  sort: SortKey;
  sortDirection: SortDirection;
  onSortChange: (sort: SortKey) => void;
  onToggleSortDirection: () => void;
  pageSize: PageSize;
  onPageSizeChange: (size: PageSize) => void;
}

/** 账号池客户端检索、状态筛选、排序与每页条数工具栏 */
export function AccountsToolbar({
  query,
  onQueryChange,
  statusGroup,
  onStatusGroupChange,
  counts,
  sort,
  sortDirection,
  onSortChange,
  onToggleSortDirection,
  pageSize,
  onPageSizeChange,
}: AccountsToolbarProps) {
  const {t} = useI18n();

  return (
    <section className="rounded-[20px] bg-muted p-3.5">
      <div className="flex flex-col gap-3 lg:flex-row lg:items-center">
        <div className="relative flex-1">
          <Search className="pointer-events-none absolute left-3 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-muted-foreground" />
          <Input
            value={query}
            onChange={(e) => onQueryChange(e.target.value)}
            placeholder={t('accounts.searchPlaceholder')}
            className="h-9 bg-background pl-8"
          />
        </div>
        <div className="-mx-0.5 flex flex-wrap items-center gap-1.5 overflow-x-auto px-0.5 pb-0.5">
          <span className="flex shrink-0 items-center gap-1 text-[11px] text-muted-foreground">
            <Coins className="h-3.5 w-3.5" />
            {t('accounts.colStatus')}
          </span>
          {(['all', ...AVAILABILITY_GROUPS] as const).map((g) => (
            <Button
              key={g}
              variant={statusGroup === g ? 'default' : 'outline'}
              size="sm"
              className="h-7 shrink-0 rounded-full px-2.5 text-[11px]"
              onClick={() => onStatusGroupChange(g)}
            >
              {g === 'all' ? t('common.all') : t(availabilityGroupLabelKey(g))}
              <span className="ml-1 tabular-nums opacity-70">{counts[g]}</span>
            </Button>
          ))}
        </div>
        <div className="flex shrink-0 flex-wrap items-center gap-1.5">
          <ArrowUpDown className="h-3.5 w-3.5 text-muted-foreground" />
          <Select value={sort} onValueChange={(v) => onSortChange(v as SortKey)}>
            <SelectTrigger className="h-9 w-[150px] bg-background" aria-label={t('accounts.sortLabel')}>
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value="default">{t('accounts.sortDefault')}</SelectItem>
              <SelectItem value="manual">{t('accounts.sortManual')}</SelectItem>
              <SelectItem value="remain">{t('accounts.sortRemain')}</SelectItem>
              <SelectItem value="credits">{t('accounts.sortCredits')}</SelectItem>
              <SelectItem value="added">{t('accounts.sortAdded')}</SelectItem>
            </SelectContent>
          </Select>
          {sort !== 'default' && sort !== 'manual' && (
            <Button
              variant="outline"
              size="sm"
              className="h-9 gap-1.5"
              aria-label={t('accounts.sortDirectionToggle', {
                direction: t(sortDirection === 'asc' ? 'accounts.sortAscending' : 'accounts.sortDescending'),
              })}
              onClick={onToggleSortDirection}
            >
              {sortDirection === 'asc' ? <ArrowUp className="h-3.5 w-3.5" /> : <ArrowDown className="h-3.5 w-3.5" />}
              {t(sortDirection === 'asc' ? 'accounts.sortAscending' : 'accounts.sortDescending')}
            </Button>
          )}
          <span className="flex shrink-0 items-center gap-1 pl-0.5 text-[11px] text-muted-foreground">
            {t('accounts.pageSize')}
          </span>
          <Select
            value={String(pageSize)}
            onValueChange={(v) => onPageSizeChange(Number(v) as PageSize)}
          >
            <SelectTrigger className="h-9 w-[92px] bg-background" aria-label={t('accounts.pageSizeAria')}>
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              {PAGE_SIZE_OPTIONS.map((n) => (
                <SelectItem key={n} value={String(n)}>{n}</SelectItem>
              ))}
            </SelectContent>
          </Select>
        </div>
      </div>
      {sort === 'added' && <p className="mt-2 text-xs text-muted-foreground">{t('accounts.sortAddedHint')}</p>}
      {sort === 'manual' && <p className="mt-2 text-xs text-muted-foreground">{t('accounts.sortManualHint')}</p>}
    </section>
  );
}
