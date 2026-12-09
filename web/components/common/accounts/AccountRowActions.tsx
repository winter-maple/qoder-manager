'use client';

import {
  Check,
  Coins,
  FolderInput,
  Gift,
  KeyRound,
  Pause,
  Play,
  RotateCcw,
  Snowflake,
  StickyNote,
  Trash2,
  Zap,
} from 'lucide-react';
import {accountApi} from '@/lib/api';
import {isAccountBanned, rateLimitedModels} from '@/lib/account-status';
import {fmtDateTime} from '@/lib/format';
import {useI18n} from '@/lib/i18n/provider';
import type {Account} from '@/lib/types';
import type {RunAccountAction} from '@/components/common/accounts/useAccountsPool';
import {ConfirmDialog} from '@/components/common/layout/ConfirmDialog';
import {Button} from '@/components/ui/button';

export interface AccountRowActionsProps {
  account: Account;
  groupId: number | null;
  isAdmin: boolean;
  hasCustomGroups: boolean;
  busy: boolean;
  onEditNote: (a: Account) => void;
  onCheckin: (file: string) => Promise<void>;
  onRunAction: RunAccountAction;
  onRefreshCredits: (file: string) => Promise<void>;
  onOpenCooling: (a: Account) => void;
  onOpenMove: (a: Account) => void;
}

/** 单账号操作按钮组（桌面表格与移动端卡片共用） */
export function AccountRowActions({
  account: a,
  groupId,
  isAdmin,
  hasCustomGroups,
  busy,
  onEditNote,
  onCheckin,
  onRunAction,
  onRefreshCredits,
  onOpenCooling,
  onOpenMove,
}: AccountRowActionsProps) {
  const {t} = useI18n();
  const canCheckin = a.checkin_supported !== false;
  const checkinDone = a.checkin_today != null;
  const paused = a.disabled_by_panel === true;
  const viaBit = a.manual_disabled === true;
  const autoDisabled = a.disabled === true;
  const off = paused || viaBit;
  const stopped = paused || viaBit || autoDisabled;
  const hasClearableState =
    a.cooling === true ||
    rateLimitedModels(a).length > 0 ||
    (a.manual_disabled === true &&
      Boolean(a.manual_reason && a.manual_reason.startsWith('手动冷却')));

  return (
    <div className="flex flex-wrap justify-end gap-1 md:flex-nowrap md:gap-0.5">
      {/* 备注（issue #67）：任何状态下的账号都能写备注 */}
      <Button
        variant="ghost"
        size="icon"
        className="h-7 w-7 rounded-md"
        title={a.note ? t('accounts.noteEditTitle') : t('accounts.noteAdd')}
        disabled={busy}
        onClick={() => onEditNote(a)}
      >
        <StickyNote className={'h-3.5 w-3.5 ' + (a.note ? 'text-amber-600 dark:text-amber-400' : '')} />
      </Button>
      {(!off || viaBit) && canCheckin && !(a.manual_disabled && a.skip_tasks) && (
        <Button
          variant="ghost"
          size="icon"
          className={
            'h-7 w-7 rounded-md ' +
            (checkinDone
              ? 'text-emerald-600 hover:text-emerald-600 disabled:opacity-100 dark:text-emerald-400'
              : '')
          }
          title={
            checkinDone
              ? t('accounts.checkinDoneTitle', {at: fmtDateTime(a.checkin_today as number)})
              : t('accounts.checkin')
          }
          disabled={busy || checkinDone}
          onClick={() => void onCheckin(a.file)}
        >
          {checkinDone ? <Check className="h-3.5 w-3.5" /> : <Gift className="h-3.5 w-3.5" />}
        </Button>
      )}
      {(!off || viaBit) && (
        <>
          <Button
            variant="ghost"
            size="icon"
            className="h-7 w-7 rounded-md"
            title={t('accounts.test')}
            disabled={busy}
            onClick={() => onRunAction(a.file, () => accountApi.test(a.file, groupId), t('accounts.testDone'))}
          >
            <Zap className="h-3.5 w-3.5" />
          </Button>
          <Button
            variant="ghost"
            size="icon"
            className="h-7 w-7 rounded-md"
            title={t('accounts.refreshToken')}
            disabled={busy}
            onClick={() => onRunAction(a.file, () => accountApi.refresh(a.file, groupId), t('accounts.refreshDone'))}
          >
            <KeyRound className="h-3.5 w-3.5" />
          </Button>
          {/* 单号刷新积分（issue #432） */}
          <Button
            variant="ghost"
            size="icon"
            className="h-7 w-7 rounded-md"
            title={t('accounts.refreshOneCredits')}
            disabled={busy}
            onClick={() => void onRefreshCredits(a.file)}
          >
            <Coins className="h-3.5 w-3.5" />
          </Button>
        </>
      )}
      {!paused && hasClearableState && (
        <ConfirmDialog
          title={t('accounts.forceClearCoolingTitle')}
          description={t('accounts.forceClearCoolingDesc')}
          confirmText={t('accounts.forceClearCoolingConfirm')}
          destructive
          onConfirm={() => onRunAction(
            a.file,
            () => accountApi.clearCooling(a.file, groupId),
            t('accounts.forceClearCoolingDone'),
            true,
          )}
          trigger={
            <Button
              variant="ghost"
              size="icon"
              className="h-7 w-7 rounded-md text-rose-600 hover:text-rose-700 dark:text-rose-400"
              title={t('accounts.forceClearCooling')}
              disabled={busy}
            >
              <RotateCcw className="h-3.5 w-3.5" />
            </Button>
          }
        />
      )}
      {!paused && (
        <Button
          variant="ghost"
          size="icon"
          className={
            'h-7 w-7 rounded-md ' +
            (a.cooling ? 'text-sky-600 hover:text-sky-700 dark:text-sky-400' : 'text-sky-500 hover:text-sky-600')
          }
          title={a.cooling ? t('accounts.adjustCooling') : t('accounts.forceCooling')}
          disabled={busy}
          onClick={() => onOpenCooling(a)}
        >
          <Snowflake className="h-3.5 w-3.5" />
        </Button>
      )}
      {isAdmin && hasCustomGroups && (
        <Button
          variant="ghost"
          size="icon"
          className="h-7 w-7 rounded-md"
          title={t('accounts.move')}
          disabled={busy}
          onClick={() => onOpenMove(a)}
        >
          <FolderInput className="h-3.5 w-3.5" />
        </Button>
      )}
      <Button
        variant="ghost"
        size="icon"
        className={
          'h-7 w-7 rounded-md ' +
          (stopped ? 'text-emerald-600 hover:text-emerald-600' : 'text-amber-600 hover:text-amber-600')
        }
        title={isAccountBanned(a) ? t('accounts.bannedHint') : stopped ? t('accounts.enableTitle') : t('accounts.disableTitle')}
        disabled={busy || isAccountBanned(a)}
        onClick={() => onRunAction(
          a.file,
          () => accountApi.setDisabled(a.file, !stopped, groupId),
          stopped ? t('accounts.enabled') : (viaBit ? t('accounts.manualDisabled') : t('accounts.disabled')),
        )}
      >
        {stopped ? <Play className="h-3.5 w-3.5" /> : <Pause className="h-3.5 w-3.5" />}
      </Button>
      <ConfirmDialog
        title={t('accounts.deleteTitle')}
        description={t('accounts.deleteDesc', {name: a.nickname || a.uid})}
        contentClassName="max-w-[min(380px,calc(100%-2rem))] sm:max-w-[380px]"
        confirmText={t('accounts.delete')}
        destructive
        onConfirm={() => onRunAction(a.file, () => accountApi.remove(a.file, groupId), t('accounts.deleted'))}
        trigger={
          <Button variant="ghost" size="icon" className="h-7 w-7 rounded-md text-red-500 hover:text-red-600" title={t('accounts.delete')}>
            <Trash2 className="h-3.5 w-3.5" />
          </Button>
        }
      />
    </div>
  );
}
