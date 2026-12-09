'use client';

import {RotateCcw} from 'lucide-react';
import type {Account, ApiKey} from '@/lib/types';
import {useT} from '@/lib/i18n/provider';
import {Button} from '@/components/ui/button';
import {Input} from '@/components/ui/input';
import {Label} from '@/components/ui/label';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';

/** 默认时间范围（今日），供筛选初始态与重置判断共用 */
export const DEFAULT_DAYS = 'today';

/** 「账号」筛选里「未采集」的字面量值；「全部账号」沿用 `all` */
export const ACCOUNT_NONE = 'none';

/** uid8 形状白名单，与后端 `account_filter_clause` 保持同步 */
export const UID8_RE = /^[A-Za-z0-9_-]{4,16}$/;

export interface AccountFilterOption {
  value: string;
  label: string;
}

/**
 * 账号筛选下拉选项：按 uid8 归组并过滤当前版本；重名昵称追加 uid8，
 * uid8 碰撞时合并为一项并标注合并账号数，确保 SelectItem value/key 唯一。
 */
export function accountFilterOptions(
  accounts: Account[],
  realm: 'cn' | 'global',
  format: (name: string, uid8: string) => string,
  formatCollision: (names: string, count: number, uid8: string) => string,
): AccountFilterOption[] {
  const byUid8 = new Map<string, string[]>();
  for (const a of accounts) {
    if ((a.realm ?? 'cn') !== realm) continue;
    const uid8 = a.uid.slice(0, 8).toLowerCase();
    if (!UID8_RE.test(uid8) || uid8 === ACCOUNT_NONE) continue;
    const bucket = byUid8.get(uid8);
    if (bucket) bucket.push(a.nickname || a.uid);
    else byUid8.set(uid8, [a.nickname || a.uid]);
  }
  const nameCount = new Map<string, number>();
  for (const names of byUid8.values()) {
    for (const name of names) nameCount.set(name, (nameCount.get(name) ?? 0) + 1);
  }
  const out: AccountFilterOption[] = [];
  for (const [uid8, names] of byUid8) {
    const distinct = Array.from(new Set(names));
    let label: string;
    if (names.length > 1) {
      label = formatCollision(distinct.join(' / '), names.length, uid8);
    } else {
      label = (nameCount.get(names[0]) ?? 0) > 1 ? format(names[0], uid8) : names[0];
    }
    out.push({value: uid8, label});
  }
  return out;
}

export interface LogsFilterBarProps {
  days: string;
  onDaysChange: (v: string) => void;
  keyId: string;
  onKeyIdChange: (v: string) => void;
  keys: ApiKey[];
  account: string;
  onAccountChange: (v: string) => void;
  accountOptions: AccountFilterOption[];
  status: string;
  onStatusChange: (v: string) => void;
  model: string;
  onModelChange: (v: string) => void;
  ip: string;
  onIpChange: (v: string) => void;
  isFiltered: boolean;
  onReset: () => void;
}

/** 请求日志 7 列筛选工具栏（下拉即时生效、文本项防抖生效、一键重置） */
export function LogsFilterBar({
  days,
  onDaysChange,
  keyId,
  onKeyIdChange,
  keys,
  account,
  onAccountChange,
  accountOptions,
  status,
  onStatusChange,
  model,
  onModelChange,
  ip,
  onIpChange,
  isFiltered,
  onReset,
}: LogsFilterBarProps) {
  const t = useT();

  return (
    <section className="rounded-[20px] bg-muted p-4">
      <div className="grid grid-cols-2 items-end gap-3 md:grid-cols-7">
        <div className="space-y-1.5">
          <Label className="text-[11px] text-muted-foreground">{t('logs.filterRange')}</Label>
          <Select value={days} onValueChange={onDaysChange}>
            <SelectTrigger className="bg-background" aria-label={t('logs.filterRange')}><SelectValue /></SelectTrigger>
            <SelectContent>
              <SelectItem value="today">{t('stats.today')}</SelectItem>
              <SelectItem value="1">{t('logs.last24h')}</SelectItem>
              <SelectItem value="7">{t('stats.last7')}</SelectItem>
              <SelectItem value="30">{t('stats.last30')}</SelectItem>
              <SelectItem value="90">{t('stats.last90')}</SelectItem>
            </SelectContent>
          </Select>
        </div>
        <div className="space-y-1.5">
          <Label className="text-[11px] text-muted-foreground">{t('logs.filterKey')}</Label>
          <Select value={keyId} onValueChange={onKeyIdChange}>
            <SelectTrigger className="bg-background" aria-label={t('logs.filterKey')}><SelectValue /></SelectTrigger>
            <SelectContent>
              <SelectItem value="all">{t('logs.allKeys')}</SelectItem>
              {keys.map((k) => (
                <SelectItem key={k.id} value={String(k.id)}>{k.name}</SelectItem>
              ))}
            </SelectContent>
          </Select>
        </div>
        <div className="space-y-1.5">
          <Label className="text-[11px] text-muted-foreground">{t('logs.filterAccount')}</Label>
          <Select value={account} onValueChange={onAccountChange}>
            <SelectTrigger className="bg-background" aria-label={t('logs.filterAccount')}><SelectValue /></SelectTrigger>
            <SelectContent>
              <SelectItem value="all">{t('logs.allAccounts')}</SelectItem>
              <SelectItem value={ACCOUNT_NONE}>{t('logs.accountNone')}</SelectItem>
              {accountOptions.map((opt) => (
                <SelectItem key={opt.value} value={opt.value}>{opt.label}</SelectItem>
              ))}
            </SelectContent>
          </Select>
        </div>
        <div className="space-y-1.5">
          <Label className="text-[11px] text-muted-foreground">{t('accounts.colStatus')}</Label>
          <Select value={status} onValueChange={onStatusChange}>
            <SelectTrigger className="bg-background" aria-label={t('accounts.colStatus')}><SelectValue /></SelectTrigger>
            <SelectContent>
              <SelectItem value="all">{t('common.all')}</SelectItem>
              <SelectItem value="ok">{t('common.success')}</SelectItem>
              <SelectItem value="error">{t('common.failure')}</SelectItem>
            </SelectContent>
          </Select>
        </div>
        <div className="space-y-1.5">
          <Label className="text-[11px] text-muted-foreground">{t('nav.models')}</Label>
          <Input value={model} onChange={(e) => onModelChange(e.target.value)} placeholder={t('common.all')} className="bg-background" />
        </div>
        <div className="space-y-1.5">
          <Label className="text-[11px] text-muted-foreground">{t('logs.filterIp')}</Label>
          <Input value={ip} onChange={(e) => onIpChange(e.target.value)} placeholder={t('common.all')} className="bg-background" />
        </div>
        <Button
          variant="outline"
          className="rounded-full"
          disabled={!isFiltered}
          onClick={onReset}
        >
          <RotateCcw />
          {t('logs.reset')}
        </Button>
      </div>
    </section>
  );
}
