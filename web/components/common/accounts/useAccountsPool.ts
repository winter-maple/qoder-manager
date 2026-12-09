'use client';

import {useCallback, useEffect, useMemo, useRef, useState} from 'react';
import {useHeartbeat} from '@/lib/use-heartbeat';
import {useAsyncAll} from '@/lib/use-async-data';
import {notify} from '@/lib/toast';
import {accountApi, upstreamApi, upstreamsApi, errText} from '@/lib/api';
import {classifyCheckinAllResult, classifySingleCheckinResult} from '@/lib/checkin-feedback';
import {mergePoolStatus, needsRelogin} from '@/lib/account-status';
import {useI18n} from '@/lib/i18n/provider';
import {translateBackendMessage} from '@/lib/i18n/tasklog';
import type {Realm} from '@/lib/realm-context';
import type {
  Account,
  CreditExpiry,
  CreditsMeta,
  UpstreamEndpoint,
  UpstreamStatus,
} from '@/lib/types';

export interface AccountActionResult {
  message?: string;
  ok?: boolean;
  credits?: number | null;
  expiries?: CreditExpiry[];
}

export type RunAccountAction = (
  file: string,
  fn: () => Promise<unknown>,
  okMsg: string,
  preferOkMsg?: boolean,
) => Promise<void>;

/**
 * 账号池页面核心数据与操作 hook：
 *  · 三份独立异步数据（账号池、上游状态、分组清单）各自退化，避免单点失败拖垮整页；
 *  · 30 秒心跳刷新运行时状态（账号池 + 上游状态），不触发首屏骨架闪烁；
 *  · 实时积分查询带 scope/reqId/mounted 并发保护，切分组或切区域不串数、不卡死 busy；
 *  · 统一封装批量/单号操作、线路修改、分组删除与扫码登录后的延迟补刷计时器。
 */
export function useAccountsPool(realm: Realm, isAdmin: boolean) {
  const {t} = useI18n();

  /**
   * 账号分组（多账号池）：一个分组 = 一套上游实例（账号池）。
   * null = 默认分组（升级前那套，行为逐字不变）；其余 = 上游记录的 id。
   */
  const [groupId, setGroupId] = useState<number | null>(null);
  const [busyFile, setBusyFile] = useState<string | null>(null);
  const [proxyRoutes, setProxyRoutes] = useState<string[] | null>(null);
  const [checkinAllBusy, setCheckinAllBusy] = useState(false);
  const [refreshTokensBusy, setRefreshTokensBusy] = useState(false);

  /** 每个账号积分是实时查询还是命中缓存（含缓存已存在秒数） */
  const [creditsMeta, setCreditsMeta] = useState<Record<string, CreditsMeta>>({});
  /**
   * 查到的积分按 uid 单独存一份，渲染时再叠加到账号上。
   * 不能直接改写账号列表：积分请求与账号列表是并发的，
   * 积分常常先返回，那时列表还是空的，就地改写会落空。
   */
  const [liveCredits, setLiveCredits] = useState<Record<string, number>>({});
  /** 进页面时自动拉实时积分失败：不致命，回退到上游快照并在顶部给一句说明 */
  const [creditsFailed, setCreditsFailed] = useState(false);
  const [creditsBusy, setCreditsBusy] = useState(false);

  /** 账号池主数据，单独一个 hook 精确反映首屏就绪与失败态 */
  const {values, errors, isInitialLoading, isInitialFailed, isRefreshing, reload} =
    useAsyncAll({pool: () => accountApi.list(groupId)}, [groupId], [], {cacheKey: 'accounts:pool'});

  /** 当前分组的上游状态（冷却 / 成功计数 / 池内成员），失败时降级为「未知」 */
  const poolStatus = useAsyncAll(
    {upstream: () => upstreamApi.status(groupId)},
    [groupId],
    [],
    {cacheKey: 'accounts:status'},
  );

  /** 分组清单不随 groupId 变化，切分组时不清空切换条 */
  const groupList = useAsyncAll(
    {groups: () => upstreamsApi.list()},
    [],
    [],
    {cacheKey: 'accounts:groups'},
  );

  const accounts: Account[] | undefined = values.pool?.accounts;
  const upstream: UpstreamStatus | null = poolStatus.values.upstream ?? null;
  const groups: UpstreamEndpoint[] = useMemo(
    () => groupList.values.groups?.items || [],
    [groupList.values.groups?.items],
  );
  const reloadPoolStatus = poolStatus.reload;
  const reloadGroupList = groupList.reload;

  const groupInfo = values.pool
    ? {name: values.pool.upstream?.name || '', manageable: values.pool.manageable !== false}
    : null;

  const poolRefreshFailed = !isInitialLoading && !isInitialFailed && 'pool' in errors;
  const upstreamFailed = 'upstream' in poolStatus.errors;
  const groupsFailed = 'groups' in groupList.errors;

  /** 三份数据各刷各的，合并返回是否全部成功 */
  const reloadAll = useCallback(async () => {
    const [a, b, c] = await Promise.all([reload(), reloadPoolStatus(), reloadGroupList()]);
    return a && b && c;
  }, [reload, reloadPoolStatus, reloadGroupList]);

  const creditsReqIdRef = useRef(0);
  const creditsScopeRef = useRef(`${groupId ?? ''}:${realm}`);
  creditsScopeRef.current = `${groupId ?? ''}:${realm}`;
  const creditsMountedRef = useRef(true);
  useEffect(() => {
    creditsMountedRef.current = true;
    return () => {
      creditsMountedRef.current = false;
    };
  }, []);

  // 打开页面 / 切换分组与区域时自动拉一次实时积分（走 60 秒服务端 TTL 缓存）
  useEffect(() => {
    let alive = true;
    creditsReqIdRef.current += 1;
    setCreditsBusy(false);
    setLiveCredits({});
    setCreditsMeta({});
    setCreditsFailed(false);
    (async () => {
      try {
        const r = await accountApi.refreshCredits(false, groupId, undefined, realm);
        if (!alive) return;
        setLiveCredits(
          Object.fromEntries(
            Object.entries(r.credits).filter(([, v]) => typeof v === 'number') as [string, number][],
          ),
        );
        setCreditsMeta(r.meta ?? {});
        setCreditsFailed(false);
      } catch {
        if (alive) setCreditsFailed(true);
      }
    })();
    return () => {
      alive = false;
    };
  }, [groupId, realm]);

  // 30 秒心跳仅刷新账号池与上游状态，避免骨架闪屏
  const heartbeatReload = useCallback(
    () => { void reload(); void reloadPoolStatus(); },
    [reload, reloadPoolStatus],
  );
  useHeartbeat(heartbeatReload, 30000);

  /** 强制刷新当前分组与区域全部账号的实时积分 */
  const refreshCredits = useCallback(async () => {
    const reqScope = creditsScopeRef.current;
    const reqId = ++creditsReqIdRef.current;
    setCreditsBusy(true);
    try {
      const r = await accountApi.refreshCredits(true, groupId, undefined, realm);
      if (!creditsMountedRef.current || creditsScopeRef.current !== reqScope) return;
      setLiveCredits(
        Object.fromEntries(
          Object.entries(r.credits).filter(([, v]) => typeof v === 'number') as [string, number][],
        ),
      );
      setCreditsMeta(r.meta ?? {});
      if (r.failed.length === 0) {
        setCreditsFailed(false);
        notify.ok(t('accounts.creditsRefreshed'), t('accounts.creditsRefreshedDetail', {ok: r.succeeded, total: r.total}));
      } else {
        if (r.succeeded > 0) setCreditsFailed(false);
        notify.warn(t('accounts.creditsPartial'), t('accounts.creditsPartialDetail', {ok: r.succeeded, total: r.total}));
      }
    } catch (e) {
      if (creditsMountedRef.current && creditsScopeRef.current === reqScope) notify.err(errText(e));
    } finally {
      if (creditsMountedRef.current && creditsReqIdRef.current === reqId) setCreditsBusy(false);
    }
  }, [groupId, realm, t]);

  /** 只刷新单个账号的积分（issue #432）：账号多时不必把整池都打一遍上游 */
  const refreshOneCredits = useCallback(async (file: string) => {
    const reqScope = creditsScopeRef.current;
    const reqId = ++creditsReqIdRef.current;
    setCreditsBusy(true);
    try {
      const r = await accountApi.refreshCredits(true, groupId, file);
      if (!creditsMountedRef.current || creditsScopeRef.current !== reqScope) return;
      const num = Object.fromEntries(
        Object.entries(r.credits).filter(([, v]) => typeof v === 'number') as [string, number][],
      );
      setLiveCredits((prev) => ({...prev, ...num}));
      setCreditsMeta((prev) => ({...prev, ...(r.meta ?? {})}));
      if (r.failed.length === 0) {
        setCreditsFailed(false);
        notify.ok(t('accounts.creditsRefreshed'), t('accounts.creditsRefreshedDetail',
          {ok: r.succeeded, total: r.total}));
      } else {
        notify.warn(t('accounts.creditsPartial'), t('accounts.creditsPartialDetail',
          {ok: r.succeeded, total: r.total}));
      }
    } catch (e) {
      if (creditsMountedRef.current && creditsScopeRef.current === reqScope) notify.err(errText(e));
    } finally {
      if (creditsMountedRef.current && creditsReqIdRef.current === reqId) setCreditsBusy(false);
    }
  }, [groupId, t]);

  /** 一键刷新所有账号的 accessToken（真的续期，末尾只重载一次上游） */
  const refreshAllTokens = useCallback(async () => {
    setRefreshTokensBusy(true);
    try {
      const r = await accountApi.refreshAllTokens(groupId, realm);
      if (r.succeeded === r.total) {
        notify.ok(
          t('accounts.refreshTokensDone'),
          t('accounts.refreshTokensDoneDetail', {ok: r.succeeded, total: r.total}),
        );
      } else {
        notify.warn(
          t('accounts.refreshTokensPartial', {failed: r.total - r.succeeded}),
          t('accounts.refreshTokensPartialDetail', {ok: r.succeeded, total: r.total}),
        );
      }
      await reloadAll();
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setRefreshTokensBusy(false);
    }
  }, [reloadAll, groupId, realm, t]);

  /** 批量签到：按实际到账/已领/无新增/失败分档提示，绝不把 +0 写成成功 */
  const checkinAll = useCallback(async () => {
    setCheckinAllBusy(true);
    try {
      const r = await accountApi.checkinAll(groupId, realm);
      const fb = classifyCheckinAllResult(r, {t, translateMessage: translateBackendMessage});
      notify[fb.level](fb.title, fb.description);
      await reloadAll();
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setCheckinAllBusy(false);
    }
  }, [reloadAll, groupId, realm, t]);

  // 代理线路列表（上游配置）
  useEffect(() => {
    let active = true;
    accountApi.proxies().then((data) => {
      if (active) setProxyRoutes(data.routes);
    }).catch((error) => { if (active) notify.err(errText(error)); });
    return () => { active = false; };
  }, []);

  /** 上游「账号管理接口」（admin.enabled）开关。null = 未知/读取中/读取失败 */
  const [adminApiEnabled, setAdminApiEnabled] = useState<boolean | null>(null);
  useEffect(() => {
    if (!isAdmin) return;
    let alive = true;
    setAdminApiEnabled(null);
    accountApi.adminApiStatus(groupId)
      .then((d) => { if (alive) setAdminApiEnabled(d.enabled); })
      .catch(() => { if (alive) setAdminApiEnabled(null); });
    return () => { alive = false; };
  }, [isAdmin, groupId]);

  const reloginHint =
    adminApiEnabled === false
      ? t('accounts.disabledQueueHintAdminOff')
      : t('accounts.disabledQueueHint');

  /** 单账号签到：按实际到账/已领/无新增/失败分档提示，并同步实时积分 */
  const runCheckinOne = useCallback(async (file: string) => {
    setBusyFile(file);
    try {
      const res = await accountApi.checkin(file, groupId);
      const uid = accounts?.find((a) => a.file === file)?.uid;
      if (typeof res.credits === 'number' && uid) {
        setLiveCredits((prev) => ({...prev, [uid]: res.credits as number}));
      }
      if (uid && res.expiries) {
        setCreditsMeta((prev) => ({
          ...prev,
          [uid]: {...prev[uid], cached: false, cache_age: null, expiries: res.expiries},
        }));
      }
      const fb = classifySingleCheckinResult(res, {t, translateMessage: translateBackendMessage});
      notify[fb.level](fb.title, fb.description);
      await reloadAll();
      window.dispatchEvent(new Event('workbuddy-manager:accounts-changed'));
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setBusyFile(null);
    }
  }, [accounts, groupId, reloadAll, t]);

  /** 执行单账号操作（测活 / 刷新 / 停用 / 清除冷却 / 删除），成功后同步底栏计数 */
  const runAccountAction: RunAccountAction = useCallback(async (
    file,
    fn,
    okMsg,
    preferOkMsg = false,
  ) => {
    setBusyFile(file);
    try {
      const res = (await fn()) as AccountActionResult;
      const ok = res.ok !== false;
      const uid = accounts?.find((a) => a.file === file)?.uid;
      if (typeof res.credits === 'number' && uid) {
        setLiveCredits((prev) => ({...prev, [uid]: res.credits as number}));
      }
      if (uid && res.expiries) {
        setCreditsMeta((prev) => ({
          ...prev,
          [uid]: {...prev[uid], cached: false, cache_age: null, expiries: res.expiries},
        }));
      }
      (ok ? notify.ok : notify.err)(ok && preferOkMsg ? okMsg : (res.message || okMsg));
      await reloadAll();
      window.dispatchEvent(new Event('workbuddy-manager:accounts-changed'));
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setBusyFile(null);
    }
  }, [accounts, reloadAll]);

  /** 更新单账号的代理线路绑定 */
  const setAccountProxy = useCallback(async (file: string, value: string) => {
    setBusyFile(file);
    try {
      const next = value === 'default' ? '' : value === '__direct__' ? 'direct' : value.slice(6);
      await accountApi.setProxy(file, next, groupId);
      notify.ok(t('accounts.proxySaved'));
      await reloadAll();
    } catch (error) {
      notify.err(errText(error));
    } finally {
      setBusyFile(null);
    }
  }, [groupId, reloadAll, t]);

  /** 删除当前分组（只删面板记录，账号目录与文件不动） */
  const deleteGroup = useCallback(async () => {
    if (groupId == null) return;
    try {
      await upstreamsApi.remove(groupId);
      notify.ok(t('accounts.groupDeleted'));
      setGroupId(null);
      await reloadGroupList();
    } catch (e) {
      notify.err(errText(e));
    }
  }, [groupId, reloadGroupList, t]);

  /**
   * 扫码登录成功后的收尾（「添加账户」与「重登」共用）：
   * 落盘后上游热加载与 revive 均在后台执行，补 3s / 8s / 15s 延迟刷新尽快落到界面。
   */
  const loginTimersRef = useRef<number[]>([]);
  const clearLoginTimers = useCallback(() => {
    for (const id of loginTimersRef.current) window.clearTimeout(id);
    loginTimersRef.current = [];
  }, []);
  useEffect(() => clearLoginTimers, [clearLoginTimers]);

  const handleLoginSuccess = useCallback(() => {
    clearLoginTimers();
    void reloadAll();
    loginTimersRef.current = [3000, 8000, 15000].map((ms) =>
      window.setTimeout(() => {
        if (creditsMountedRef.current) void reloadAll();
      }, ms),
    );
  }, [clearLoginTimers, reloadAll]);

  const merged = useMemo(() => mergePoolStatus(accounts ?? [], upstream), [accounts, upstream]);

  /** 当前分组是否与默认分组共用同一套上游实例地址（issue #94） */
  const sharedInstance = useMemo(() => {
    if (groupId == null) return false;
    const cur = groups.find((g) => g.id === groupId);
    const def = groups.find((g) => g.is_default);
    if (!cur || !def) return false;
    const addr = String(cur.base_url || '').trim();
    return addr !== '' && addr === String(def.base_url || '').trim();
  }, [groupId, groups]);

  const visible = useMemo(
    () => merged.filter((a) => (a.realm ?? 'cn') === realm),
    [merged, realm],
  );

  const pendingCheckin = useMemo(
    () =>
      visible.filter(
        (a) =>
          a.checkin_supported !== false &&
          a.disabled_by_panel !== true &&
          !(a.manual_disabled && a.skip_tasks) &&
          !a.disabled &&
          a.checkin_today == null,
      ).length,
    [visible],
  );

  const blockedCount = useMemo(
    () => visible.filter(needsRelogin).length,
    [visible],
  );

  const hasProxyUi = (proxyRoutes ?? []).length > 0 || (accounts ?? []).some((a) => a.proxy);

  return {
    groupId,
    setGroupId,
    accounts,
    groups,
    groupInfo,
    merged,
    visible,
    sharedInstance,
    pendingCheckin,
    blockedCount,
    proxyRoutes,
    hasProxyUi,
    adminApiEnabled,
    reloginHint,
    busyFile,
    isInitialLoading,
    isInitialFailed,
    isRefreshing,
    poolRefreshFailed,
    upstreamFailed,
    groupsFailed,
    creditsFailed,
    creditsBusy,
    creditsMeta,
    liveCredits,
    refreshTokensBusy,
    checkinAllBusy,
    reload,
    reloadPoolStatus,
    reloadGroupList,
    reloadAll,
    refreshCredits,
    refreshOneCredits,
    refreshAllTokens,
    checkinAll,
    runCheckinOne,
    runAccountAction,
    setAccountProxy,
    deleteGroup,
    handleLoginSuccess,
  };
}
