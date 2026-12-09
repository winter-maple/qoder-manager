import {accountApi, upstreamApi, upstreamsApi} from '@/lib/api';
import {accountGroups, tagGroup, type GroupSlice} from '@/lib/account-status';
import type {Account} from '@/lib/types';

export type CreditsResponse = Awaited<ReturnType<typeof accountApi.refreshCredits>>;

type UpstreamsListResult = Awaited<ReturnType<typeof upstreamsApi.list>>;
let _upstreamsInflight: Promise<UpstreamsListResult> | null = null;
let _upstreamsCache: {at: number; value: UpstreamsListResult} | null = null;

/** 合并同帧/2s 内的重复 `/api/upstreams` 请求，避免 loadPoolSnapshot 与 loadGroupCredits 双倍拉取。 */
export function listUpstreamsCoalesced(): Promise<UpstreamsListResult> {
  const now = Date.now();
  if (_upstreamsCache && now - _upstreamsCache.at < 2000) {
    return Promise.resolve(_upstreamsCache.value);
  }
  if (_upstreamsInflight) return _upstreamsInflight;
  const req = upstreamsApi.list()
    .then((value) => {
      _upstreamsCache = {at: Date.now(), value};
      return value;
    })
    .finally(() => {
      if (_upstreamsInflight === req) _upstreamsInflight = null;
    });
  _upstreamsInflight = req;
  return req;
}

/**
 * 取回全部分组的账号与池状态：
 *  · 分组清单在此处一并取回，逐组独立成败；
 *  · 优先复用 `/api/upstream/status` 返回的完整账号记录，避免双倍聚合；
 *  · 仅全部分组失败时抛出异常。
 */
export async function loadPoolSnapshot(): Promise<GroupSlice[]> {
  const {items} = await listUpstreamsCoalesced();
  const targets = accountGroups(items ?? []);
  const settled = await Promise.allSettled(
    targets.map(async (g): Promise<GroupSlice> => {
      const gid = g.id ?? null;
      const up = await upstreamApi.status(gid).then(
        (value) => ({status: 'fulfilled' as const, value}),
        (reason) => ({status: 'rejected' as const, reason}),
      );
      const upstream = up.status === 'fulfilled' ? up.value : null;
      const upAccounts = upstream?.connected && Array.isArray(upstream.accounts)
        ? (upstream.accounts as unknown as Account[])
        : null;
      const hasFullAccounts = upAccounts !== null && (
        upAccounts.length === 0
        || ('remain_seconds' in upAccounts[0] && 'file' in upAccounts[0])
      );
      if (hasFullAccounts) {
        return {
          gid,
          name: g.name,
          accounts: tagGroup(upAccounts, upstream, gid, g.name),
          upstream,
          error: null,
        };
      }
      try {
        const acc = await accountApi.list(gid);
        return {
          gid,
          name: g.name,
          accounts: tagGroup(acc.accounts ?? [], upstream, gid, g.name),
          upstream,
          error: null,
        };
      } catch (reason) {
        return {gid, name: g.name, accounts: [], upstream, error: reason};
      }
    }),
  );
  const slices: GroupSlice[] = settled.map((r, i) => (
    r.status === 'fulfilled' ? r.value : {
      gid: targets[i].id ?? null,
      name: targets[i].name,
      accounts: [],
      upstream: null,
      error: r.reason,
    }
  ));
  if (slices.length && slices.every((s) => s.error)) throw slices[0].error;
  return slices;
}

/** 按分组扇出拉取全部分组实时积分，复用 `listUpstreamsCoalesced()`。 */
export async function loadGroupCredits(): Promise<CreditsResponse> {
  const {items} = await listUpstreamsCoalesced();
  const targets = accountGroups(items ?? []);
  const settled = await Promise.allSettled(
    targets.map((g) => accountApi.refreshCredits(false, g.id ?? null)),
  );
  const ok = settled
    .filter((r): r is PromiseFulfilledResult<CreditsResponse> => r.status === 'fulfilled')
    .map((r) => r.value);
  if (targets.length && !ok.length) throw (settled[0] as PromiseRejectedResult).reason;
  return {
    total: ok.reduce((sum, r) => sum + (r.total ?? 0), 0),
    succeeded: ok.reduce((sum, r) => sum + (r.succeeded ?? 0), 0),
    credits: Object.assign({}, ...ok.map((r) => r.credits)),
    meta: Object.assign({}, ...ok.map((r) => r.meta)),
    failed: ok.flatMap((r) => r.failed ?? []),
  };
}
