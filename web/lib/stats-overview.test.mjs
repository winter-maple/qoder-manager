import {describe, it} from 'node:test';
import assert from 'node:assert/strict';

import {
  channelMeta,
  fmtCcsTokens,
  fmtDisplayUsd,
  fmtExactUsd,
  fmtHitRate,
  fmtLogDuration,
  fmtLogSpeed,
  logRowHitRate,
  logRowNewInput,
  metricChartAxisTick,
  metricValueOf,
  overviewTickInterval,
} from './stats-overview.ts';

describe('stats-overview formatters', () => {
  it('formats token quantities in CC Switch compact style', () => {
    assert.equal(fmtCcsTokens(0), '0');
    assert.equal(fmtCcsTokens(2410), '2,410');
    assert.equal(fmtCcsTokens(12460), '12.5K');
    assert.equal(fmtCcsTokens(418200), '418K');
    assert.equal(fmtCcsTokens(2_050_000), '2.05M');
    assert.equal(fmtCcsTokens(12_000_000), '12M');
    assert.equal(fmtCcsTokens(360_100_000), '360M');
    assert.equal(fmtCcsTokens(1_240_000_000), '1.24B');
    assert.equal(fmtCcsTokens(null), '—');
  });

  it('formats display and exact USD amounts', () => {
    assert.equal(fmtDisplayUsd(null), '—');
    assert.equal(fmtDisplayUsd(0), '$0.00');
    assert.equal(fmtDisplayUsd(84.416195), '$84.42');
    assert.equal(fmtDisplayUsd(0.0983), '$0.0983');
    assert.equal(fmtDisplayUsd(0.000012), '$0.000012');
    assert.equal(fmtExactUsd(84.416195), '$84.416195');
    assert.equal(fmtExactUsd(null), null);
  });

  it('formats hit rate, speed, and latency', () => {
    assert.equal(fmtHitRate(96.6), '96.6%');
    assert.equal(fmtHitRate(null), '—');
    assert.equal(fmtLogSpeed(89.4), '≈89 tok/s');
    assert.equal(fmtLogSpeed(6.42), '≈6.4 tok/s');
    assert.equal(fmtLogSpeed(0), '—');
    assert.equal(fmtLogDuration(450), '450ms');
    assert.equal(fmtLogDuration(10240), '≈10.2s');
    assert.equal(fmtLogDuration(null), '—');
  });
});

describe('log row derivations & chart helpers', () => {
  it('computes new input and cache hit rate safely', () => {
    assert.equal(
      logRowNewInput({prompt_tokens: 1000, cache_hit_tokens: 800, cache_miss_tokens: 200}),
      200,
    );
    assert.equal(
      logRowNewInput({prompt_tokens: 1000, cache_hit_tokens: 800, cache_miss_tokens: null}),
      200,
    );
    assert.equal(
      logRowNewInput({prompt_tokens: 1000, cache_hit_tokens: null, cache_miss_tokens: null}),
      1000,
    );
    assert.equal(logRowHitRate({prompt_tokens: 1000, cache_hit_tokens: 994}), 99.4);
    assert.equal(logRowHitRate({prompt_tokens: 1000, cache_hit_tokens: null}), null);
    assert.equal(logRowHitRate({prompt_tokens: 100, cache_hit_tokens: 150}), 100);
  });

  it('resolves channel metadata with fallback', () => {
    assert.equal(channelMeta('claude').label, 'Claude Code');
    assert.equal(channelMeta('CODEX').short, 'CX');
    assert.equal(channelMeta('customtool').label, 'CUSTOMTOOL');
    assert.equal(channelMeta(null).key, 'other');
  });

  it('extracts metric values and formats chart ticks', () => {
    const pt = {
      key: '09:00',
      label: '09:00',
      full: '2026-12-09 09:00',
      cost: 12.5,
      requests: 42,
      failed: 1,
      tokens: 120000,
      new_input_tokens: 20000,
      completion_tokens: 5000,
      cache_hit_tokens: 95000,
      cache_hit_rate: 82.6,
      credit: 3.2,
      is_now: false,
    };
    assert.equal(metricValueOf(pt, 'cost'), 12.5);
    assert.equal(metricValueOf(pt, 'requests'), 42);
    assert.equal(metricValueOf(pt, 'tokens'), 120000);
    assert.equal(metricValueOf(pt, 'cache_hit_rate'), 82.6);
    assert.equal(metricChartAxisTick(15, 'cost'), '$15');
    assert.equal(metricChartAxisTick(96.6, 'cache_hit_rate'), '97%');
    assert.equal(overviewTickInterval(24, 'hour'), 1);
    assert.equal(overviewTickInterval(7, 'day'), 0);
  });
});
