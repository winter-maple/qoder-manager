import axios, {AxiosError} from 'axios';
import {BASE_PATH} from './base-path';
import {t, tp} from './i18n';
import {translateBackendMessage} from './i18n/tasklog';
import type {Realm} from './realm-context';
import type {
  Account,
  AccountBackfillInfo,
  AccountModelUsageResponse,
  AccountUsageResponse,
  AccountsResponse,
  AgentLogSummary,
  ApiKey,
  Changelog,
  CreditExpiry,
  CreditsFlow,
  CreditsMeta,
  Me,
  ModelCatalog,
  Page,
  PlaygroundModels,
  PricingInfo,
  ProbeModelsResponse,
  ProxyProbe,
  ProxySettings,
  RequestLog,
  RoutingPolicy,
  RoutingPreviewResponse,
  RoutingSettingsResponse,
  StatsRealtime,
  StatsOverview,
  StatsSummary,
  UpdateCheck,
  UpdateStatus,
  UpstreamEndpoint,
  UpstreamStats,
  UpstreamStatus,
  UsageBreakdown,
  UsageHourPoint,
  UsagePoint,
  Versions,
  WebhookConfigResponse,
  WebhookDelivery,
  WebhookEventType,
  WebhookTargetPayload,
} from './types';

export const http = axios.create({
  baseURL: BASE_PATH,
  withCredentials: true,
  timeout: 60000,
});

/**
 * 统一抽取后端错误信息，并按当前界面语言翻译已知后端文案。
 */
export function errText(e: unknown): string {
  const ax = e as AxiosError<{detail?: unknown; error?: unknown}>;
  const d = ax?.response?.data;
  let raw = '';
  if (typeof d === 'string') {
    raw = d;
  } else if (d && typeof d === 'object') {
    if (typeof d.detail === 'string' && d.detail) {
      raw = d.detail;
    } else if (typeof d.error === 'string' && d.error) {
      raw = d.error;
    } else if (d.error && typeof d.error === 'object') {
      const msg = (d.error as {message?: unknown}).message;
      if (typeof msg === 'string' && msg) raw = msg;
    }
  }
  if (raw) return translateBackendMessage(raw);
  if (ax?.response?.status === 403) return t('error.forbidden');
  const fallback = ax?.message || '';
  return fallback ? tp(fallback) : tp('请求失败');
}

http.interceptors.response.use(
  (r) => r,
  (error: AxiosError) => {
    if (error.response?.status === 401 && typeof window !== 'undefined') {
      let hadSession = false;
      try {
        hadSession = !!window.sessionStorage.getItem('wb-me');
        window.sessionStorage.removeItem('wb-me');
      } catch {
        /* ignore restricted storage */
      }
      const path = window.location.pathname;
      const loginPath = `${BASE_PATH}/login`;
      const isRoot = path === BASE_PATH || path === `${BASE_PATH}/`;
      if (!isRoot && !path.startsWith(loginPath)) {
        window.location.href = `${loginPath}${hadSession ? '?expired=1' : ''}`;
      }
    }
    return Promise.reject(error);
  },
);

const get = async <T>(url: string, params?: Record<string, unknown>): Promise<T> =>
  (await http.get<T>(url, {params})).data;
const post = async <T>(url: string, body?: unknown): Promise<T> =>
  (await http.post<T>(url, body)).data;
const patch = async <T>(url: string, body?: unknown): Promise<T> =>
  (await http.patch<T>(url, body)).data;
const put = async <T>(url: string, body?: unknown): Promise<T> =>
  (await http.put<T>(url, body)).data;
const del = async <T>(url: string): Promise<T> => (await http.delete<T>(url)).data;

/* ── 鉴权 ───────────────────────────────────────────── */
export const authApi = {
  me: () => get<Me>('/api/me'),
  login: (username: string, password: string) =>
    post<{ok: boolean; username: string; role: string}>('/api/login', {username, password}),
  logout: () => post<{ok: boolean}>('/api/logout'),
  revokeSessions: () => post<{ok: boolean; relogin_required: boolean}>('/api/sessions/revoke'),
};

/* ── 账号 ───────────────────────────────────────────── */
const groupQs = (upstreamId?: number | null): string =>
  upstreamId == null ? '' : `?upstream_id=${encodeURIComponent(String(upstreamId))}`;

export interface AccountRiskEvent {
  id: string; uid: string; nickname: string; note?: string; group: string; realm: string;
  operation: string; http_status: number; ts: number; historical: boolean;
  acknowledged: boolean; paused: boolean | null; action_error: string;
  pause_until: number; needs_review: boolean; failures: number;
  detail?: string; detail_cn?: string;
  severity?: 'critical' | 'error' | 'warning' | 'info';
}

export const accountRiskApi = {
  list: (realm: string, upstreamId: number | null = null, allGroups = false, includeAcknowledged = false,
         activeOnly = false) =>
    get<{items: AccountRiskEvent[]; failed_groups: string[]; total: number}>('/api/account-risk',
      {realm, upstream_id: upstreamId ?? undefined, all_groups: allGroups,
       include_acknowledged: includeAcknowledged, active_only: activeOnly}),
  resume: (id: string) => post<{ok: boolean}>(`/api/account-risk/${encodeURIComponent(id)}/resume`),
  acknowledge: (id: string) => post<{ok: boolean}>(`/api/account-risk/${encodeURIComponent(id)}/acknowledge`),
};

export interface AuthStartResult {
  state: string;
  authUrl: string;
  realm: Realm;
  target?: {
    uid: string;
    nickname: string;
    realm: Realm;
    file: string;
    panel_disabled: boolean;
  };
}

export const accountApi = {
  proxies: () => get<{routes: string[]; default: string}>('/api/proxies'),
  adminApiStatus: (upstreamId?: number | null) =>
    get<{enabled: boolean | null}>('/api/accounts/admin-api-status' + groupQs(upstreamId)),
  setProxy: (filename: string, proxy: string, upstreamId?: number | null) =>
    put<{ok: boolean; proxy: string; reload_triggered: boolean}>(
      `/api/accounts/${encodeURIComponent(filename)}/proxy` + groupQs(upstreamId), {proxy}),
  list: (upstreamId?: number | null) =>
    get<AccountsResponse>('/api/accounts',
                          upstreamId == null ? undefined : {upstream_id: upstreamId}),
  order: (upstreamId?: number | null) =>
    get<{order: string[]}>('/api/accounts/order' + groupQs(upstreamId)),
  saveOrder: (order: string[], upstreamId?: number | null) =>
    put<{order: string[]}>('/api/accounts/order' + groupQs(upstreamId), {order}),
  exportZip: async (upstreamId?: number | null) => {
    const response = await http.get<Blob>('/api/accounts/export' + groupQs(upstreamId), {
      responseType: 'blob',
    });
    return response.data;
  },
  upload: (files: File[], upstreamId?: number | null, overwrite = false) => {
    const body = new FormData();
    files.forEach((file) => body.append('files', file, file.name));
    const group = groupQs(upstreamId);
    const separator = group ? '&' : '?';
    return http.post<{
      ok: boolean;
      uploaded: Array<{file: string; uid: string; updated: boolean}>;
      added: Array<{file: string; uid: string; updated: boolean}>;
      overwritten: Array<{file: string; uid: string; updated: boolean}>;
      rejected: Array<{file: string; uid?: string; message: string}>;
      failed: Array<{file: string; message: string}>;
    }>('/api/accounts/upload' + group + separator + `overwrite=${overwrite ? 'true' : 'false'}`, body)
      .then((r) => r.data);
  },
  start: (realm: Realm = 'cn', upstreamId?: number | null, region?: string,
          proxy?: string, uid?: string) =>
    post<AuthStartResult>(
      '/api/auth/start' + groupQs(upstreamId), {realm, region, proxy, uid}),
  poll: (state: string, realm?: Realm, region?: string, upstreamId?: number | null) =>
    get<{
      status: 'waiting' | 'success' | 'expired' | 'invalid' | 'realm_mismatch'
        | 'account_mismatch';
      uid?: string;
      nickname?: string;
      updated?: boolean;
      realm?: Realm;
      region_note?: string;
      expected?: Realm;
      got?: Realm;
      expected_uid?: string;
      expected_name?: string;
      revive?: {
        attempted: boolean;
        ok: boolean;
        still_disabled?: boolean | null;
        pending?: boolean;
        message?: string;
      };
    }>('/api/auth/poll', {state, realm, region, upstream_id: upstreamId ?? undefined}),
  remove: (file: string, upstreamId?: number | null) =>
    del<{success: boolean}>(`/api/accounts/${encodeURIComponent(file)}${groupQs(upstreamId)}`),
  move: (file: string, toUpstreamId: number, upstreamId?: number | null) =>
    post<{ok: boolean; file: string; uid: string;
          from: {id: number | null; name: string};
          to: {id: number | null; name: string}}>(
      `/api/accounts/${encodeURIComponent(file)}/move${groupQs(upstreamId)}`,
      {to_upstream_id: toUpstreamId}),
  setDisabled: (file: string, disabled: boolean, upstreamId?: number | null) =>
    post<{ok: boolean; file: string; disabled: boolean; changed: boolean;
          reload_triggered: boolean; message: string}>(
      `/api/accounts/${encodeURIComponent(file)}/disabled${groupQs(upstreamId)}`, {disabled}),
  checkin: (file: string, upstreamId?: number | null) =>
    post<{
      ok?: boolean;
      code: number;
      state?: string;
      message: string;
      already?: boolean;
      earned_credit?: number;
      claimed?: string[];
      credits?: number | null;
      expiries?: CreditExpiry[];
      next_available_at?: number | null;
      next_available_note?: string | null;
    }>(`/api/accounts/${encodeURIComponent(file)}/checkin${groupQs(upstreamId)}`),
  refreshCredits: (force = true, upstreamId?: number | null, file?: string, realm?: Realm) => {
    const qs = new URLSearchParams({force: force ? 'true' : 'false'});
    if (upstreamId != null) qs.set('upstream_id', String(upstreamId));
    if (file) qs.set('file', file);
    if (realm) qs.set('realm', realm);
    return post<{
      total: number;
      succeeded: number;
      credits: Record<string, number | null>;
      meta: Record<string, CreditsMeta>;
      failed: string[];
    }>(`/api/accounts/refresh-credits?${qs.toString()}`);
  },
  checkinAll: (upstreamId?: number | null, realm?: Realm) => {
    const qs = new URLSearchParams();
    if (upstreamId != null) qs.set('upstream_id', String(upstreamId));
    if (realm) qs.set('realm', realm);
    const suffix = qs.toString() ? `?${qs.toString()}` : '';
    return post<{
      total: number;
      succeeded: number;
      already: number;
      no_credit?: number;
      failed?: number;
      skipped: number;
      skip_tasks: number;
      credit_added?: number;
      next_available_at?: number | null;
      next_available_note?: string | null;
      results: {
        uid?: string;
        nickname: string; ok: boolean; message: string;
        state?: string; earned_credit?: number; claimed?: string[];
        code?: number; skipped?: boolean; already?: boolean;
        next_available_at?: number | null; next_available_note?: string | null;
      }[];
    }>('/api/accounts/checkin-all' + suffix);
  },
  upstreamLogs: (limit = 200) =>
    get<{available: boolean; lines: string[]; total: number}>('/api/upstream/logs', {limit}),
  test: (file: string, upstreamId?: number | null) =>
    post<{ok: boolean; message: string}>(
      `/api/accounts/${encodeURIComponent(file)}/test${groupQs(upstreamId)}`),
  refresh: (file: string, upstreamId?: number | null) =>
    post<{ok: boolean; message: string}>(
      `/api/accounts/${encodeURIComponent(file)}/refresh${groupQs(upstreamId)}`),
  probeModels: (files: string[], models: string[], upstreamId?: number | null, signal?: AbortSignal) =>
    http.post<ProbeModelsResponse>(
      `/api/accounts/probe-models${groupQs(upstreamId)}`,
      {accounts: files, models},
      {timeout: 180000, signal},
    ).then((r) => r.data),
  refreshAllTokens: (upstreamId?: number | null, realm?: Realm) => {
    const qs = new URLSearchParams();
    if (upstreamId != null) qs.set('upstream_id', String(upstreamId));
    if (realm) qs.set('realm', realm);
    const suffix = qs.toString() ? `?${qs.toString()}` : '';
    return post<{
      total: number;
      succeeded: number;
      failed: string[];
      results: {file: string; nickname: string; uid: string; ok: boolean; message: string}[];
      reload_triggered: boolean;
    }>(`/api/accounts/refresh-tokens${suffix}`);
  },
  clearCooling: (file: string, upstreamId?: number | null) =>
    post<{ok: boolean; message: string; uid?: string; backup?: string}>(
      `/api/accounts/${encodeURIComponent(file)}/clear-cooling${groupQs(upstreamId)}`,
    ),
  forceCooling: (
    file: string,
    body: {duration_seconds?: number; until?: string; permanent?: boolean; reason?: string},
    upstreamId?: number | null,
  ) =>
    post<{ok: boolean; message: string; uid?: string; until?: string; backup?: string}>(
      `/api/accounts/${encodeURIComponent(file)}/force-cooling${groupQs(upstreamId)}`,
      body,
    ),
  setNote: (file: string, note: string, upstreamId?: number | null) =>
    put<{ok: boolean; uid: string; note: string}>(
      `/api/accounts/${encodeURIComponent(file)}/note${groupQs(upstreamId)}`,
      {note},
    ),
  restart: (upstreamId?: number | null) =>
    post<{ok: boolean; message: string}>('/api/restart' + groupQs(upstreamId)),
};

/* ── 上游状态 ───────────────────────────────────────── */
export const upstreamApi = {
  status: (upstreamId?: number | null) =>
    get<UpstreamStatus>('/api/upstream/status',
                        upstreamId == null ? undefined : {upstream_id: upstreamId}),
};

/* ── 模型中心 ───────────────────────────────────────── */
export const modelApi = {
  catalog: (realm: Realm = 'cn', force = false) =>
    get<ModelCatalog>('/api/model-catalog', {realm, force}),
};

/* ── 聊天测试台 ─────────────────────────────────────── */
export const playgroundApi = {
  models: (realm: Realm = 'cn') =>
    get<PlaygroundModels>('/api/playground/models', {realm}),
};

/* ── 账号池分组 & API 密钥 ──────────────────────────── */
export type UpstreamWrite = {
  name: string;
  base_url: string;
  api_key?: string;
  note?: string;
  enabled?: boolean;
  auth_dir?: string;
  container?: string;
};

export const upstreamsApi = {
  list: () => get<{items: UpstreamEndpoint[]}>('/api/upstreams'),
  create: (body: UpstreamWrite) => post<UpstreamEndpoint>('/api/upstreams', body),
  update: (id: number, body: Partial<UpstreamWrite>) =>
    patch<UpstreamEndpoint>(`/api/upstreams/${id}`, body),
  remove: (id: number) => del<{ok: boolean}>(`/api/upstreams/${id}`),
};

export const keyApi = {
  list: () => get<ApiKey[]>('/api/keys'),
  create: (body: Partial<ApiKey>) => post<ApiKey>('/api/keys', body),
  update: (id: number, body: Partial<ApiKey>) => patch<ApiKey>(`/api/keys/${id}`, body),
  remove: (id: number) => del<{ok: boolean}>(`/api/keys/${id}`),
  reveal: (id: number) => post<{id: number; name: string; prefix: string; key: string}>(
    `/api/keys/${id}/reveal`),
  checkModels: (models: string[], realm: string) =>
    post<{checked: boolean; unknown: string[]; reason?: string}>(
      '/api/keys/check-models', {models, realm}),
};

/* ── 日志 ───────────────────────────────────────────── */
export const logApi = {
  list: (params: Record<string, unknown>) =>
    get<Page<RequestLog> & {agent_summary?: AgentLogSummary}>('/api/logs', params),
  clear: () => post<{ok: boolean}>('/api/logs/clear'),
  accountBackfill: () => get<AccountBackfillInfo>('/api/logs/account-backfill'),
};

/* ── 用量统计 ───────────────────────────────────────── */
export interface StatsRange {
  start?: string;
  end?: string;
}

export interface StatsOverviewParams {
  days?: number;
  realm?: Realm;
  start?: string;
  end?: string;
  channel?: string;
  model?: string;
  account?: string;
  key_id?: string;
}

export const statsApi = {
  summary: (realm?: Realm) => get<StatsSummary>('/api/stats/summary', {realm}),
  overview: (params: StatsOverviewParams) => get<StatsOverview>('/api/stats/overview', {...params}),
  daily: (days = 30, realm?: Realm, range?: StatsRange) =>
    get<UsagePoint[]>('/api/stats/daily', {days, realm, ...range}),
  hourly: (day?: string, realm?: Realm) =>
    get<UsageHourPoint[]>('/api/stats/hourly', {day, realm}),
  creditsFlow: (days = 30, realm?: Realm, range?: StatsRange) =>
    get<CreditsFlow>('/api/stats/credits', {days, realm, ...range}),
  byModel: (days = 30, realm?: Realm, range?: StatsRange) =>
    get<UsageBreakdown[]>('/api/stats/by-model', {days, realm, ...range}),
  byKey: (days = 30, realm?: Realm, range?: StatsRange) =>
    get<UsageBreakdown[]>('/api/stats/by-key', {days, realm, ...range}),
  byAccount: (days = 30, realm?: Realm, range?: StatsRange) =>
    get<AccountUsageResponse>('/api/stats/by-account', {days, realm, ...range}),
  byAccountModel: (days = 30, realm?: Realm, range?: StatsRange) =>
    get<AccountModelUsageResponse>('/api/stats/by-account-model', {days, realm, ...range}),
  upstream: () => get<UpstreamStats>('/api/stats/upstream'),
  rebuildUsage: () =>
    post<{rows_before: number; rows_after: number; requests_delta: number; tokens_delta: number}>(
      '/api/stats/rebuild-usage',
    ),
  repairUsage: () =>
    post<{repaired: number; requests: number; tokens: number}>('/api/stats/repair-usage'),
  realtime: (days = 1) => get<StatsRealtime>('/api/stats/realtime', {days}),
};

/* ── 全局出口代理与计费价目 ─────────────────────────── */
export const proxyApi = {
  settings: () => get<ProxySettings>('/api/settings/proxy'),
  saveSettings: (body: {mode?: 'env' | 'direct' | 'system' | 'custom'; url?: string;
                           http_proxy?: string; update_proxy?: string;
                           global_proxy_enabled?: boolean}) =>
    put<ProxySettings>('/api/settings/proxy', body),
  probeGlobal: (body?: {mode?: 'env' | 'direct' | 'system' | 'custom'; url?: string}) =>
    post<ProxyProbe>('/api/settings/proxy/probe', body ?? {}),
};

export const settingsApi = {
  pricing: () => get<PricingInfo>('/api/settings/pricing'),
  savePricing: (body: Record<string, unknown> | null) =>
    put<PricingInfo>('/api/settings/pricing', body),
};

export type {Account};

/* ── 系统维护（一键更新与更新日志）──────────────────── */
export const systemApi = {
  updateStatus: () => get<UpdateStatus>('/api/system/update-status'),
  checkUpdate: (force = false) => get<UpdateCheck>('/api/system/check-update', {force}),
  versions: () => get<Versions>('/api/system/versions'),
  startUpdate: (target: 'manager' | 'upstream' | 'both', source: 'release' | 'uploaded' = 'release') =>
    post<{ok: boolean; message: string}>('/api/system/update', {target, source}),
  clearUpdateStatus: () =>
    del<{ok: boolean; message: string}>('/api/system/update-status'),
  changelog: () => get<Changelog>('/api/system/changelog'),
};

/* ── qoder2api 原生能力接口 ────────────────────────── */
export interface QoderDesktopCred {
  path: string;
  source?: string;
  realm?: string;
  uid?: string;
  nickname?: string;
  readable?: boolean;
  valid?: boolean;
  expired?: boolean;
  error?: string;
}

export const qoderApi = {
  importPat: (pat: string, realm: Realm) =>
    post<{ok: boolean; uid: string; nickname: string; realm: Realm}>('/api/accounts/import-pat', {pat, realm}),
  scanDesktop: () =>
    post<{detected: QoderDesktopCred[]; pool_uids: string[]}>('/api/accounts/import-desktop', {}),
  importDesktop: (body: {path?: string; realm?: Realm; all?: boolean}) =>
    post<{ok: boolean; imported: Record<string, unknown>[]}>('/api/accounts/import-desktop', body),
  tasksView: (realm?: Realm) =>
    get<{
      view: Record<string, unknown>;
      scheduler: Record<string, unknown>;
      activity: Record<string, unknown>[];
      cycle?: {
        cycle_date?: string;
        start_at?: number;
        end_at?: number;
        next_available_at?: number;
        next_available_note?: string;
      };
    }>('/api/tasks/qoder', {realm}),
  runAllTasks: (realm?: Realm) =>
    post<{
      ok: boolean;
      total?: number;
      succeeded?: number;
      already?: number;
      no_credit?: number;
      failed?: number;
      skipped?: number;
      skip_tasks?: number;
      credit_added: number;
      next_available_at?: number | null;
      next_available_note?: string | null;
      results: {
        uid?: string;
        nickname?: string;
        ok?: boolean;
        state?: string;
        already?: boolean;
        earned_credit?: number;
        message?: string;
        next_available_at?: number | null;
        next_available_note?: string | null;
      }[];
    }>('/api/tasks/run-all', realm ? {realm} : {}),
  runTravel: (realm?: Realm) =>
    post<{
      ok: boolean;
      claimed?: number;
      already?: number;
      not_available?: number;
      failed?: number;
      credit_added?: number;
      results: Record<string, unknown>[];
    }>('/api/tasks/travel', realm ? {realm} : {}),
  toggleScheduler: (enabled?: boolean) =>
    post<Record<string, unknown>>('/api/scheduler/toggle', enabled === undefined ? {} : {enabled}),
  triggerScheduler: () =>
    post<{ok: boolean; message?: string; status?: Record<string, unknown>}>('/api/scheduler/trigger', {}),
  settings: () => get<Record<string, unknown>>('/api/qoder/settings'),
  saveSettings: (body: Record<string, unknown>) => post<Record<string, unknown>>('/api/qoder/settings', body),
  changePassword: (current: string, nextPassword: string) =>
    post<{ok: boolean}>('/api/panel/password', {current, new: nextPassword}),
  diagQueue: (body: {uid?: string; model?: string; realm?: Realm}) =>
    post<Record<string, unknown>>('/api/qoder/diag/queue', body),
  shutdown: () => post<{ok: boolean; stopping?: boolean; restart_hint?: string}>('/api/qoder/shutdown', {confirm: true}),
};

/* ── Webhook 告警通知 ─────────────────────────────────────── */
export const webhookApi = {
  config: () => get<WebhookConfigResponse>('/api/settings/webhooks'),
  save: (body: {
    enabled: boolean;
    cooldown_minutes: number;
    low_credit_threshold: number;
    expiring_warn_days: number;
    events: Record<WebhookEventType, boolean>;
    targets: WebhookTargetPayload[];
  }) => put<WebhookConfigResponse>('/api/settings/webhooks', body),
  test: (body: {target_id?: string; target?: WebhookTargetPayload}) =>
    post<WebhookDelivery>('/api/settings/webhooks/test', body),
};

/* ── 路由调度与临期积分优先 ──────────────────────────────── */
export const routingApi = {
  config: () => get<RoutingSettingsResponse>('/api/settings/routing'),
  save: (body: Partial<RoutingPolicy> & {policy?: RoutingPolicy; revision?: string}) =>
    put<RoutingSettingsResponse>('/api/settings/routing', body),
  preview: (body: {model?: string; realm?: string; draft?: {policy?: RoutingPolicy}}) =>
    post<RoutingPreviewResponse>('/api/settings/routing/preview', body),
};
