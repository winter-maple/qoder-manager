import {describe, it} from 'node:test';
import assert from 'node:assert/strict';

import {AsyncMemoryCache, makeAsyncCacheKey} from './async-cache.ts';

describe('AsyncMemoryCache', () => {
  it('stores and retrieves non-empty snapshots within TTL', () => {
    const cache = new AsyncMemoryCache(4, 1000);
    cache.set('k1', {a: 1}, 100);
    assert.deepEqual(cache.get('k1', 1000, 500), {a: 1});
    assert.equal(cache.get('k1', 1000, 1101), null);
    assert.equal(cache.size, 0);
  });

  it('ignores empty objects and evicts least-recently-used entries', () => {
    const cache = new AsyncMemoryCache(2, 60_000);
    cache.set('empty', {}, 100);
    assert.equal(cache.size, 0);

    cache.set('a', {v: 1}, 100);
    cache.set('b', {v: 2}, 101);
    // Touch 'a' so 'b' becomes oldest
    assert.deepEqual(cache.get('a', 60_000, 102), {v: 1});
    cache.set('c', {v: 3}, 103);

    assert.equal(cache.get('b', 60_000, 104), null);
    assert.deepEqual(cache.get('a', 60_000, 104), {v: 1});
    assert.deepEqual(cache.get('c', 60_000, 104), {v: 3});
  });

  it('supports prefix and full clear plus composite key formatting', () => {
    const cache = new AsyncMemoryCache(10, 60_000);
    const k1 = makeAsyncCacheKey('stats:overview', '["cn"]', '[]');
    const k2 = makeAsyncCacheKey('stats:logs', '["cn"]', '[1]');
    const k3 = makeAsyncCacheKey('dashboard:main', '["cn"]', '[]');
    assert.equal(makeAsyncCacheKey('', '[]', '[]'), null);

    cache.set(k1, {ok: 1}, 10);
    cache.set(k2, {ok: 2}, 10);
    cache.set(k3, {ok: 3}, 10);

    cache.clear('stats:');
    assert.equal(cache.get(k1, 60_000, 20), null);
    assert.equal(cache.get(k2, 60_000, 20), null);
    assert.deepEqual(cache.get(k3, 60_000, 20), {ok: 3});

    cache.clear();
    assert.equal(cache.size, 0);
  });
});
