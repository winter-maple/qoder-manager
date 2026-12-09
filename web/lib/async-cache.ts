/**
 * Pure in-memory SWR cache for client-side page transitions.
 *
 * Zero external imports so `node --experimental-strip-types --test` executes
 * tests directly without a bundler. Bounded LRU prevents unbounded growth,
 * TTL ensures stale snapshots expire, and prefix clearing supports logout.
 */

export const DEFAULT_CACHE_TTL_MS = 5 * 60_000;
export const DEFAULT_CACHE_MAX_ENTRIES = 80;

interface CacheEntry {
  values: Record<string, unknown>;
  at: number;
}

export class AsyncMemoryCache {
  private readonly store = new Map<string, CacheEntry>();
  private readonly maxEntries: number;
  private readonly defaultTtlMs: number;

  constructor(
    maxEntries = DEFAULT_CACHE_MAX_ENTRIES,
    defaultTtlMs = DEFAULT_CACHE_TTL_MS,
  ) {
    this.maxEntries = Math.max(1, maxEntries);
    this.defaultTtlMs = Math.max(0, defaultTtlMs);
  }

  get<T extends Record<string, unknown>>(
    key: string | null | undefined,
    ttlMs = this.defaultTtlMs,
    now = Date.now(),
  ): Partial<T> | null {
    if (!key) return null;
    const hit = this.store.get(key);
    if (!hit) return null;
    if (ttlMs > 0 && now - hit.at > ttlMs) {
      this.store.delete(key);
      return null;
    }
    // Refresh LRU recency
    this.store.delete(key);
    this.store.set(key, hit);
    return hit.values as Partial<T>;
  }

  set(
    key: string | null | undefined,
    values: Record<string, unknown>,
    now = Date.now(),
  ): void {
    if (!key) return;
    if (!values || Object.keys(values).length === 0) return;
    if (this.store.has(key)) this.store.delete(key);
    this.store.set(key, {values, at: now});
    while (this.store.size > this.maxEntries) {
      const oldest = this.store.keys().next().value;
      if (oldest === undefined) break;
      this.store.delete(oldest);
    }
  }

  clear(prefix?: string): void {
    if (!prefix) {
      this.store.clear();
      return;
    }
    for (const k of Array.from(this.store.keys())) {
      if (k.startsWith(prefix)) this.store.delete(k);
    }
  }

  get size(): number {
    return this.store.size;
  }
}

export function makeAsyncCacheKey(
  namespace: string | undefined,
  depsKey: string,
  refreshKey: string,
): string | null {
  const ns = (namespace ?? '').trim();
  if (!ns) return null;
  return `${ns}::${depsKey}::${refreshKey}`;
}

const globalAsyncCache = new AsyncMemoryCache();

export function getAsyncCache<T extends Record<string, unknown>>(
  key: string | null | undefined,
  ttlMs?: number,
): Partial<T> | null {
  return globalAsyncCache.get<T>(key, ttlMs);
}

export function setAsyncCache(
  key: string | null | undefined,
  values: Record<string, unknown>,
): void {
  globalAsyncCache.set(key, values);
}

export function clearAsyncCache(prefix?: string): void {
  globalAsyncCache.clear(prefix);
}
