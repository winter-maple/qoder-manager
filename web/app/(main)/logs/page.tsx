'use client';

import {useCallback, useEffect, useMemo, useRef, useState} from 'react';
import {Trash2, TriangleAlert} from 'lucide-react';
import {useHeartbeat} from '@/lib/use-heartbeat';
import {notify} from '@/lib/toast';
import {keyApi, logApi, accountApi} from '@/lib/api';
import {useAsyncAll} from '@/lib/use-async-data';
import {useDebounced} from '@/lib/use-debounce';
import type {Account, ApiKey, RequestLog} from '@/lib/types';
import {PageHeader} from '@/components/common/layout/PageHeader';
import {ConfirmDialog} from '@/components/common/layout/ConfirmDialog';
import {LoadError} from '@/components/common/states/LoadError';
import {AgentInsightStrip, type TraceFilter} from '@/components/common/logs/AgentTracePanel';
import {
  ACCOUNT_NONE,
  DEFAULT_DAYS,
  LogsFilterBar,
  accountFilterOptions,
} from '@/components/common/logs/LogsFilterBar';
import {LogsSkeleton, LogsTable} from '@/components/common/logs/LogsTable';
import {LogDetailDrawer} from '@/components/common/logs/LogDetailDrawer';
import {useAuth} from '@/lib/auth-context';
import {useRealm} from '@/lib/realm-context';
import {todayKeyLocal} from '@/lib/usage-chart';
import {Button} from '@/components/ui/button';
import {useT} from '@/lib/i18n/provider';

const PAGE_SIZE = 20;

const EMPTY_LOGS: RequestLog[] = [];
const EMPTY_KEYS: ApiKey[] = [];
const EMPTY_ACCOUNTS: Account[] = [];

export default function LogsPage() {
  const t = useT();
  const {isAdmin} = useAuth();
  const {realm} = useRealm();
  const [page, setPage] = useState(1);
  const [detail, setDetail] = useState<RequestLog | null>(null);

  const [keyId, setKeyId] = useState('all');
  const [status, setStatus] = useState('all');
  const [days, setDays] = useState(DEFAULT_DAYS);
  const [account, setAccount] = useState('all');
  const [traceFilter, setTraceFilter] = useState<TraceFilter>('all');
  const [model, setModel] = useState('');
  const [ip, setIp] = useState('');

  const backToFirstPage = useCallback(() => setPage(1), []);
  const [modelQ, applyModel] = useDebounced(model, 400, backToFirstPage);
  const [ipQ, applyIp] = useDebounced(ip, 400, backToFirstPage);

  // 切版本时回到第 1 页并重置账号筛选与详情抽屉，避免跨版本空表
  const lastRealm = useRef(realm);
  if (lastRealm.current !== realm) {
    lastRealm.current = realm;
    if (page !== 1) setPage(1);
    setAccount('all');
    if (detail !== null) setDetail(null);
  }

  const {
    values,
    errors: logErrors,
    isInitialLoading,
    isInitialFailed,
    isRefreshing,
    reload: reloadLogs,
  } = useAsyncAll(
    {
      logs: () => {
        const isToday = days === 'today';
        const today = isToday ? todayKeyLocal() : undefined;
        return logApi.list({
          page,
          size: PAGE_SIZE,
          key_id: keyId === 'all' ? undefined : keyId,
          model: modelQ || undefined,
          status: status === 'all' ? undefined : status,
          ip: ipQ || undefined,
          days: isToday ? undefined : (Number(days) || undefined),
          start: today,
          end: today,
          realm,
          account: account === 'all' ? undefined : account,
          trace: traceFilter === 'all' ? undefined : traceFilter,
        });
      },
    },
    [realm],
    [page, days, keyId, status, modelQ, ipQ, account, traceFilter],
    {cacheKey: 'logs:list'},
  );

  const {
    values: keyValues,
    errors: keyErrors,
    reload: reloadKeys,
  } = useAsyncAll({keys: () => keyApi.list()}, [], [], {cacheKey: 'logs:keys'});

  const {
    values: accountValues,
    errors: accountErrors,
    reload: reloadAccounts,
  } = useAsyncAll({accounts: () => accountApi.list()}, [], [], {cacheKey: 'logs:accounts'});

  const {
    values: backfillValues,
    errors: backfillErrors,
    reload: reloadBackfill,
  } = useAsyncAll(
    {backfill: isAdmin ? () => logApi.accountBackfill() : () => Promise.resolve(undefined)},
    [isAdmin],
  );
  const backfill = backfillValues.backfill;

  const logs: RequestLog[] = values.logs?.items ?? EMPTY_LOGS;
  const total = values.logs?.total ?? 0;
  const agentSummary = values.logs?.agent_summary;
  const keys: ApiKey[] = keyValues.keys ?? EMPTY_KEYS;
  const accounts: Account[] = accountValues.accounts?.accounts ?? EMPTY_ACCOUNTS;

  const accountOptions = useMemo(
    () =>
      accountFilterOptions(
        accounts,
        realm,
        (name, uid8) => t('logs.accountNameWithUid', {name, uid8}),
        (names, count, uid8) => t('logs.accountCollisionLabel', {names, count, uid8}),
      ),
    [accounts, realm, t],
  );

  const hasAccounts = accountValues.accounts !== undefined;
  const staleSelectedAccount =
    hasAccounts
    && account !== 'all'
    && account !== ACCOUNT_NONE
    && !accountOptions.some((o) => o.value === account);
  useEffect(() => {
    if (staleSelectedAccount) {
      setAccount('all');
    }
  }, [staleSelectedAccount]);

  const failedCount = Object.keys(logErrors).length + Object.keys(keyErrors).length
    + Object.keys(accountErrors).length + Object.keys(backfillErrors).length;

  /** 重试时也更新账号诊断，不能让过期告警一直留在页面上。 */
  const retry = useCallback(() => {
    void reloadLogs();
    void reloadKeys();
    void reloadAccounts();
    if (isAdmin) void reloadBackfill();
  }, [reloadLogs, reloadKeys, reloadAccounts, reloadBackfill, isAdmin]);

  // 列表和账号诊断一起更新；后台回填恢复后横幅会自动消失。
  useHeartbeat(() => {
    void reloadLogs();
    void reloadAccounts();
    if (isAdmin) void reloadBackfill();
  }, 60000);

  const pages = Math.max(1, Math.ceil(total / PAGE_SIZE));
  const hasLogsData = values.logs !== undefined;
  useEffect(() => {
    if (hasLogsData && page > pages) {
      setPage(pages);
    }
  }, [hasLogsData, page, pages]);

  function refetchFromFirstPage() {
    if (page === 1) reloadLogs();
    else setPage(1);
  }

  const isFiltered =
    keyId !== 'all' || status !== 'all' || days !== DEFAULT_DAYS || model !== '' || ip !== ''
    || account !== 'all' || traceFilter !== 'all';

  function resetFilters() {
    setKeyId('all');
    setTraceFilter('all');
    setStatus('all');
    setDays(DEFAULT_DAYS);
    setModel('');
    setIp('');
    setAccount('all');
    applyModel('');
    applyIp('');
    setPage(1);
  }

  const header = (
    <PageHeader
      title={t('logs.title')}
      description={t('logs.description')}
      actions={
        <>
          {isAdmin && (
            <ConfirmDialog
              title={t('logs.clearTitle')}
              description={t('logs.clearDesc')}
              confirmText={t('common.clear')}
              destructive
              onConfirm={async () => {
                await logApi.clear();
                notify.ok(t('logs.cleared'));
                refetchFromFirstPage();
              }}
              trigger={
                <Button variant="outline" size="sm" className="rounded-full text-red-500">
                  <Trash2 />
                  {t('common.clear')}
                </Button>
              }
            />
          )}
        </>
      }
    />
  );

  if (isInitialFailed || isInitialLoading) {
    return (
      <div className="flex flex-col gap-4 md:gap-6">
        {header}
        {isInitialFailed ? (
          <LoadError variant="page" onRetry={retry} />
        ) : (
          <LogsSkeleton />
        )}
      </div>
    );
  }

  return (
    <div className="flex flex-col gap-4 md:gap-6" aria-busy={isRefreshing}>
      {header}

      {failedCount > 0 && <LoadError message={t('state.partialFailed')} onRetry={retry} />}

      {backfill?.hint && (
        <div className="flex flex-wrap items-start gap-2 rounded-[20px] border border-amber-500/30 bg-amber-500/10 px-4 py-3 text-[11px] leading-relaxed text-amber-800 dark:text-amber-200">
          <TriangleAlert className="mt-0.5 size-3.5 shrink-0" />
          <span className="min-w-0 flex-1">
            {t('logs.accountBackfillHint', {
              mode: backfill.mode,
              source: backfill.source,
            })}
            {' '}
            {backfill.hint}
          </span>
          <button
            type="button"
            className="underline underline-offset-2"
            onClick={() => void reloadBackfill()}
          >
            {t('logs.accountBackfillRecheck')}
          </button>
        </div>
      )}

      <LogsFilterBar
        days={days}
        onDaysChange={(v) => { setDays(v); setPage(1); }}
        keyId={keyId}
        onKeyIdChange={(v) => { setKeyId(v); setPage(1); }}
        keys={keys}
        account={account}
        onAccountChange={(v) => { setAccount(v); setPage(1); }}
        accountOptions={accountOptions}
        status={status}
        onStatusChange={(v) => { setStatus(v); setPage(1); }}
        model={model}
        onModelChange={setModel}
        ip={ip}
        onIpChange={setIp}
        isFiltered={isFiltered}
        onReset={resetFilters}
      />

      <AgentInsightStrip
        summary={agentSummary}
        traceFilter={traceFilter}
        onSelectFilter={(next) => {
          setTraceFilter(next);
          setPage(1);
        }}
      />

      <LogsTable
        logs={logs}
        total={total}
        page={page}
        pages={pages}
        onPageChange={setPage}
        onSelectLog={setDetail}
      />

      <LogDetailDrawer detail={detail} onClose={() => setDetail(null)} />
    </div>
  );
}
