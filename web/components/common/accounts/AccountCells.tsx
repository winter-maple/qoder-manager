'use client';

import {ListX} from 'lucide-react';
import {useI18n} from '@/lib/i18n/provider';
import {translateBackendMessage} from '@/lib/i18n/tasklog';
import {expiryBarPercent, expiryVisual, fmtAgo, fmtDateTime, fmtNumber, fmtRemain} from '@/lib/format';
import {
  availabilityLabelKey,
  availabilityOf,
  disabledReasonText,
  isAccountBanned,
  isDegraded,
  rateLimitedModels,
} from '@/lib/account-status';
import type {Account, CreditsMeta} from '@/lib/types';
import {CreditCountdown} from '@/components/common/accounts/CreditCountdown';
import {Badge} from '@/components/ui/badge';
import {Button} from '@/components/ui/button';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import {Tooltip, TooltipContent, TooltipTrigger} from '@/components/ui/tooltip';

/** 头像（首字母） */
export function AccountAvatar({account: a}: {account: Account}) {
  return (
    <div
      className={
        'grid h-7 w-7 shrink-0 place-items-center rounded-full text-[11px] font-semibold ' +
        (a.is_expired ? 'bg-muted-foreground/20 text-muted-foreground' : 'bg-primary text-primary-foreground')
      }
    >
      {(a.nickname || '?').charAt(0)}
    </div>
  );
}

/**
 * 账号状态徽章（表格与移动端卡片共用）。
 * 分档顺序与文案取自 `lib/account-status`，与首页健康快照保持同一套口径。
 */
export function AccountStatusBadge({
  account: a,
  isAdmin,
  reloginHint,
}: {
  account: Account;
  isAdmin: boolean;
  reloginHint: string;
}) {
  const {t} = useI18n();
  const tier = availabilityOf(a);
  const label = t(availabilityLabelKey(tier, a));

  if (tier === 'disabled') {
    const rawReason = disabledReasonText(a);
    const reason = rawReason ? translateBackendMessage(rawReason) : '';
    const tipLines = [
      reason ? t('accounts.disabledReason', {reason}) : null,
      isAccountBanned(a) ? t('accounts.bannedHint') : isAdmin ? reloginHint : null,
    ].filter(Boolean) as string[];
    return (
      <Tooltip>
        <TooltipTrigger asChild>
          <Badge variant="destructive" className="cursor-help rounded-full">
            {label}
          </Badge>
        </TooltipTrigger>
        {tipLines.length > 0 && (
          <TooltipContent className="max-w-[280px] py-2">
            <div className="space-y-1 text-left leading-4">
              {tipLines.map((line, i) => (
                <p key={i}>{line}</p>
              ))}
            </div>
          </TooltipContent>
        )}
      </Tooltip>
    );
  }
  if (tier === 'disabledByPanel') {
    return (
      <Badge
        variant="secondary"
        className="rounded-full text-muted-foreground"
        title={t('accounts.badgeDisabledByPanelTitle')}
      >
        {label}
      </Badge>
    );
  }
  if (tier === 'needsRelogin') {
    return (
      <Badge
        variant="secondary"
        className="rounded-full text-rose-600 dark:text-rose-400"
        title={t('accounts.badgeNeedsReloginTitle')}
      >
        {label}
      </Badge>
    );
  }
  if (tier === 'riskPaused') {
    return <Badge variant="outline" className="rounded-full text-amber-600" title={t('risk.recovery')}>{label}</Badge>;
  }
  if (tier === 'manualDisabled') {
    const reason = a.manual_reason ? translateBackendMessage(String(a.manual_reason)) : '';
    const nl = String.fromCharCode(10);
    return (
      <Badge
        variant="secondary"
        className="rounded-full text-muted-foreground"
        title={t('accounts.badgeManualDisabledTitle') + (reason ? nl + reason : '')}
      >
        {label}
      </Badge>
    );
  }
  if (tier === 'expired') {
    return <Badge variant="destructive" className="rounded-full">{label}</Badge>;
  }
  if (tier === 'unknown') {
    return (
      <Badge
        variant="secondary"
        className="rounded-full text-muted-foreground"
        title={t('accounts.badgeUnknownTitle')}
      >
        {label}
      </Badge>
    );
  }
  if (tier === 'cooling') {
    const secs = a.cool_remaining_sec;
    const left = typeof secs === 'number' && secs > 0 ? fmtRemain(secs) : '';
    const limited: string[] = [];
    const missing: string[] = [];
    const sep = t('common.listSeparator');
    for (const m of a.rate_limited_models ?? []) {
      const r = m.reason ?? '';
      (r.startsWith('11102') ? missing : limited).push(m.model);
    }
    const tip = [
      isDegraded(a)
        ? t('accounts.degradedReason', {n: a.consecutive_fails ?? 0})
        : '',
      left ? t('accounts.etaRecovery', {left}) : '',
      limited.length ? t('accounts.limitedModels', {models: limited.join(sep)}) : '',
      missing.length
        ? t('accounts.missingModels', {models: missing.join(sep)})
        : '',
    ]
      .filter(Boolean)
      .join('\n');
    const total = limited.length + missing.length;
    return (
      <Badge
        variant="secondary"
        className="max-w-full flex-wrap justify-start whitespace-normal rounded-full text-left text-amber-600 dark:text-amber-400"
        title={tip || undefined}
      >
        <span>{label}{left ? ` · ${left}` : ''}</span>
        {total > 0 && <span className="ml-1 opacity-70">{t('accounts.modelsCount', {count: total, n: total})}</span>}
      </Badge>
    );
  }
  if (tier === 'neverSucceeded') {
    const errs = typeof a.err_total === 'number' ? a.err_total : 0;
    return (
      <Badge
        variant="secondary"
        className="rounded-full text-rose-600 dark:text-rose-400"
        title={t('accounts.badgeNeverSucceededTitle', {errs})}
      >
        {label}
      </Badge>
    );
  }
  if (tier === 'notLoaded') {
    const why = String(a.invalid_reason || '');
    return (
      <Badge
        variant="secondary"
        className="rounded-full text-rose-600 dark:text-rose-400"
        title={why ? t('accounts.badgeNotLoadedWhy', {why}) : t('accounts.badgeNotLoadedTitle')}
      >
        {label}
      </Badge>
    );
  }
  return (
    <Badge variant="secondary" className="rounded-full text-emerald-600 dark:text-emerald-400">
      {label}
    </Badge>
  );
}

/** 账号级「不参与定时任务」（issue #437）徽章 */
export function AccountSkipTasksBadge({account: a}: {account: Account}) {
  const {t} = useI18n();
  if (a.skip_tasks !== true) return null;
  return (
    <Badge
      variant="outline"
      className="shrink-0 rounded-full border-muted-foreground/30 px-1.5 py-0 text-[10px] font-normal text-muted-foreground"
      title={t('accounts.skipTasksBadgeTitle')}
    >
      <ListX className="mr-0.5 h-3 w-3" />
      {t('accounts.skipTasksBadge')}
    </Badge>
  );
}

/** 模型受限详情按需展开入口 */
export function AccountModelLimitButton({
  account: a,
  onOpenLimits,
}: {
  account: Account;
  onOpenLimits: (a: Account) => void;
}) {
  const {t} = useI18n();
  const limited = rateLimitedModels(a);
  if (!limited.length) return null;
  return (
    <Button
      variant="outline"
      size="sm"
      className="h-auto max-w-full cursor-pointer whitespace-normal rounded-lg px-2 py-1 text-left text-[11px] text-amber-600 dark:text-amber-400"
      aria-haspopup="dialog"
      onClick={() => onOpenLimits(a)}
    >
      {t('accounts.modelLimitBadge', {extra: limited.length > 1 ? ` +${limited.length - 1}` : ''})}
    </Button>
  );
}

/**
 * 积分余额 + 数据来源标注（实时 / 缓存 / 上游快照）+ SOTA 专属积分 + 到期倒计时。
 * 「需重登」优先于任何余额，避免展示失效前的旧余额误导用户。
 */
export function AccountCreditsCell({
  account: a,
  liveCredits,
  creditsMeta,
}: {
  account: Account;
  liveCredits: Record<string, number>;
  creditsMeta: Record<string, CreditsMeta>;
}) {
  const {t, tp} = useI18n();

  if (a.needs_relogin) {
    return (
      <span
        className="text-xs text-rose-600 dark:text-rose-400"
        title={t('accounts.badgeNeedsReloginTitle')}
      >
        {t('accounts.badgeNeedsRelogin')}
      </span>
    );
  }

  const live = liveCredits[a.uid];
  const value = live ?? a.credits;
  if (value === null || value === undefined) {
    return (
      <span
        className="text-xs text-muted-foreground"
        title={t('accounts.creditsNoneTitle')}
      >
        —
      </span>
    );
  }

  const meta = creditsMeta[a.uid];
  const fromSnapshot = live === undefined;
  const tone = fromSnapshot
    ? 'text-muted-foreground'
    : value <= 0
      ? 'text-red-600 dark:text-red-400'
      : value < 200
        ? 'text-amber-600 dark:text-amber-400'
        : 'text-foreground';
  const composition = meta?.composition ?? a.credits_composition ?? [];
  const generalBuckets = composition.filter((b) => b.kind !== 'sota');
  const dedicatedBuckets = composition.filter((b) => b.kind === 'sota' && (b.remain ?? 0) > 0);
  const dedicatedTotal =
    meta?.dedicated_credits ??
    a.dedicated_credits ??
    dedicatedBuckets.reduce((sum, b) => sum + (b.remain ?? 0), 0);
  const generalSummary =
    generalBuckets.length > 1
      ? generalBuckets
          .filter((b) => (b.remain ?? 0) > 0 || (b.size ?? 0) > 0)
          .map((b) => `${tp(b.name).replace(/\s*Credits$/i, '')} ${fmtNumber(b.remain)}`)
          .join(' · ')
      : '';
  const formatBucketLine = (b: {name: string; remain: number; size?: number; expires_at?: number | null}) => {
    const sizeStr = b.size ? ` / ${fmtNumber(b.size)}` : '';
    const expStr = b.expires_at ? t('accounts.bucketExpiresAt', {time: fmtDateTime(b.expires_at)}) : '';
    return `${tp(b.name)}: ${fmtNumber(b.remain)}${sizeStr}${expStr}`;
  };
  const generalTooltip = generalBuckets.length
    ? [t('accounts.generalCreditsHeader'), ...generalBuckets.map(formatBucketLine)].join('\n')
    : t('accounts.creditsTitle');
  const dedicatedTooltip = dedicatedBuckets.length
    ? [
        t('accounts.dedicatedCreditsHeader'),
        ...dedicatedBuckets.map(formatBucketLine),
      ].join('\n')
    : '';

  return (
    <span className="inline-flex max-w-full flex-col items-start gap-1">
      <span className="inline-flex max-w-full flex-wrap items-center gap-1.5">
        <span
          className={`text-xs font-medium tabular-nums ${tone}`}
          title={generalTooltip}
        >
          {fmtNumber(value)}
        </span>
        {dedicatedTotal > 0 && (
          <span
            className="rounded-full bg-sky-500/15 px-1.5 py-0.5 text-[10px] font-medium leading-3 tabular-nums text-sky-600 dark:text-sky-400"
            title={dedicatedTooltip}
          >
            {t('accounts.dedicatedBadge', {n: fmtNumber(dedicatedTotal)})}
          </span>
        )}
        {fromSnapshot ? (
          <span
            className="rounded-full bg-muted px-1.5 py-0.5 text-[11px] leading-3 text-muted-foreground"
            title={t('accounts.snapshotTitle')}
          >
            {t('accounts.snapshot')}
          </span>
        ) : (
          meta &&
          (meta.cached ? (
            <span
              className="rounded-full bg-amber-500/15 px-1.5 py-0.5 text-[10px] leading-3 text-amber-600 dark:text-amber-400"
              title={t('accounts.cacheTitle')}
            >
              {meta.cache_age != null ? t('accounts.cacheAge', {n: meta.cache_age}) : t('accounts.cache')}
            </span>
          ) : (
            <span
              className="rounded-full bg-emerald-500/15 px-1.5 py-0.5 text-[10px] leading-3 text-emerald-600 dark:text-emerald-400"
              title={t('accounts.liveTitle')}
            >
              {t('accounts.live')}
            </span>
          ))
        )}
      </span>
      {generalSummary && (
        <span
          className="whitespace-normal text-[10px] leading-3.5 text-muted-foreground tabular-nums"
          title={generalTooltip}
        >
          {generalSummary}
        </span>
      )}
      <CreditCountdown expiries={fromSnapshot ? undefined : meta?.expiries} />
    </span>
  );
}

/** Token 有效期进度条与最近续期时间 */
export function AccountExpiryCell({account: a}: {account: Account}) {
  const {t} = useI18n();
  if (a.expires_at <= 0) {
    return <div className="w-[150px] text-[11px] text-muted-foreground">{t('metric.unknown')}</div>;
  }
  const pct = expiryBarPercent(a.remain_seconds, a.ttl_seconds);
  const vis = expiryVisual(a.remain_seconds);
  const issued = a.issued_at ?? null;
  return (
    <div className="mx-auto w-full max-w-[140px]">
      <div className={`mb-1 text-[11px] font-medium tabular-nums ${vis.textClass}`}>
        {fmtRemain(a.remain_seconds)}
      </div>
      <div className="h-1.5 overflow-hidden rounded-full bg-border">
        <div className="h-full rounded-full transition-all" style={{width: `${pct}%`, background: vis.barColor}} />
      </div>
      {issued != null && (
        <div
          className="mt-1 text-[11px] text-muted-foreground"
          title={t('accounts.issuedAt', {at: fmtDateTime(issued)})}
        >
          {t('accounts.lastRenewed', {ago: fmtAgo(issued)})}
        </div>
      )}
    </div>
  );
}

/** 代理线路选择单元格（管理员可切换，只读角色展示文本） */
export function AccountProxyCell({
  account: a,
  isAdmin,
  proxyRoutes,
  busy,
  onChangeProxy,
}: {
  account: Account;
  isAdmin: boolean;
  proxyRoutes: string[] | null;
  busy: boolean;
  onChangeProxy: (file: string, value: string) => Promise<void>;
}) {
  const {t} = useI18n();
  const direct = a.proxy === '__direct__' || a.proxy === 'direct' || a.proxy === 'none';
  if (!isAdmin) {
    return <span className="text-xs">{direct ? t('accounts.proxyDirectOnly') : (a.proxy || t('accounts.proxyDirect'))}</span>;
  }
  return (
    <Select
      value={direct ? '__direct__' : (a.proxy ? `route:${a.proxy}` : 'default')}
      disabled={proxyRoutes === null || busy}
      onValueChange={(value) => { void onChangeProxy(a.file, value); }}
    >
      <SelectTrigger className="h-8 min-w-[100px] max-w-[155px] text-xs" aria-label={t('accounts.proxyLine')}>
        <SelectValue />
      </SelectTrigger>
      <SelectContent>
        <SelectItem value="default">{t('accounts.proxyDirect')}</SelectItem>
        <SelectItem value="__direct__">{t('accounts.proxyDirectOnly')}</SelectItem>
        {a.proxy && !direct && !(proxyRoutes ?? []).includes(a.proxy) && (
          <SelectItem value={`route:${a.proxy}`}>{a.proxy} ({t('accounts.proxyMissing')})</SelectItem>
        )}
        {(proxyRoutes ?? []).map((route) => <SelectItem key={route} value={`route:${route}`}>{route}</SelectItem>)}
      </SelectContent>
    </Select>
  );
}
