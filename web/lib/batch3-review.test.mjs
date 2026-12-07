/**
 * Review Batch 3 regression checks: WebUI concurrency, lifecycle, storage, IME, and i18n fixes.
 *
 * Run with Node >= 22.6:
 *     node web/lib/batch3-review.test.mjs
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import {fileURLToPath} from 'node:url';
import {planProbeBatches} from './probe-batches.ts';
import {availabilityOf} from './account-status.ts';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const WEB = path.resolve(HERE, '..');
const readWeb = (rel) => fs.readFileSync(path.join(WEB, rel), 'utf8');

// 1. planProbeBatches bounds and exact pair coverage
{
  const accs = Array.from({length: 9}, (_, i) => `u${i}.json`);
  const models = Array.from({length: 8}, (_, i) => `m${i}`);
  const batches = planProbeBatches(accs, models);
  assert.ok(batches.length > 0, 'batches should be non-empty');
  const seen = new Set();
  for (const b of batches) {
    assert.ok(b.accounts.length >= 1 && b.accounts.length <= 4, `accounts per batch <= 4, got ${b.accounts.length}`);
    assert.ok(b.models.length >= 1 && b.models.length <= 6, `models per batch <= 6, got ${b.models.length}`);
    assert.ok(b.accounts.length * b.models.length <= 12, `combos per batch <= 12, got ${b.accounts.length * b.models.length}`);
    for (const a of b.accounts) {
      for (const m of b.models) {
        const k = `${a}\0${m}`;
        assert.ok(!seen.has(k), `duplicate combo ${k}`);
        seen.add(k);
      }
    }
  }
  assert.equal(seen.size, accs.length * models.length, 'all account x model pairs covered exactly once');
}

// 2. availabilityOf: locally known expired / riskPaused must NOT be masked by poolUnknown
{
  assert.equal(
    availabilityOf({uid: 'u-exp', file: 'u-exp.json', poolUnknown: true, is_expired: true}),
    'expired',
  );
  assert.equal(
    availabilityOf({uid: 'u-risk', file: 'u-risk.json', poolUnknown: true, refresh_risk: {needs_review: true, until: 0}}),
    'riskPaused',
  );
  assert.equal(
    availabilityOf({uid: 'u-ok', file: 'u-ok.json', poolUnknown: true, is_expired: false}),
    'unknown',
  );
}

// 3. H-22 AddAccountDialog generation token & close timer cleanup + DialogBody inner wrapper
{
  const src = readWeb('components/common/accounts/AddAccountDialog.tsx');
  assert.ok(src.includes('genRef') && src.includes('closeTimerRef'), 'AddAccountDialog tracks generation & auto-close timer');
  assert.ok(src.includes('if (gen !== genRef.current) return;'), 'AddAccountDialog aborts stale async OAuth callbacks');
  assert.ok(!src.includes('<DialogBody className="space-y-'), 'AddAccountDialog does not apply space-y-* directly on DialogBody');
}

// 4. H-23 Playground stream abort on realm change/unmount, 401 redirect, and empty array guard
{
  const src = readWeb('app/(main)/playground/page.tsx');
  assert.ok(src.includes('streamGenRef'), 'Playground tracks stream generation');
  assert.ok(src.includes('if (res.status === 401)'), 'Playground redirects on 401');
  assert.ok(src.includes('if (cur.length === 0) return cur;'), 'Playground guards empty msgs before indexing');
  assert.ok(src.includes('const ok = await reloadModels()'), 'Playground awaits reloadModels before notifying');
}

// 5. H-24 Dashboard field spelling
{
  const src = readWeb('app/(main)/dashboard/page.tsx');
  assert.ok(src.includes("'remain_seconds' in upAccounts[0]"), 'Dashboard checks remain_seconds');
  assert.ok(!src.includes("'remaining_sec' in upAccounts[0]"), 'Dashboard removed misspelled remaining_sec');
}

// 6. H-25 Accounts refreshAllTokens deps, credits scope guard, unmount timer cleanup
{
  const src = readWeb('app/(main)/accounts/page.tsx');
  assert.ok(src.includes('[reloadAll, groupId, realm, t]'), 'refreshAllTokens includes realm and t deps');
  assert.ok(src.includes('creditsScopeRef'), 'refreshCredits validates active realm/group scope');
  assert.ok(src.includes('clearLoginTimers'), 'login success timers are tracked and cleared on unmount');
  assert.ok(/clearPress\(\);\r?\n\s*document\.removeEventListener/.test(src), 'drag long-press timer cleared on unmount');
}

// 7. H-26 ModelProbeDialog unmount abort + API timeout/signal
{
  const src = readWeb('components/common/accounts/ModelProbeDialog.tsx');
  assert.ok(src.includes('abortRef.current?.abort()') && src.includes('mountedRef'), 'ModelProbeDialog aborts on stop and unmount');
  const apiSrc = readWeb('lib/api.ts');
  assert.ok(apiSrc.includes('timeout: 180000, signal'), 'accountApi.probeModels supports signal and 180s timeout');
}

// 8. ManagementBar storage try/catch & skipServer logout; FloatingDock Link; AiChatInput IME
{
  const bar = readWeb('components/common/layout/ManagementBar.tsx');
  assert.ok(bar.includes('logout({skipServer: true})'), 'revokeSessions skips redundant /api/logout');
  assert.ok(!/^\s*window\.localStorage\.(get|set)Item/m.test(bar.replace(/try\s*\{[^}]*\}/gs, '')),
    'ManagementBar wraps all localStorage accesses in try/catch');

  const dock = readWeb('components/ui/floating-dock.tsx');
  assert.ok(dock.includes("import Link from 'next/link'") && dock.includes('<Link'), 'FloatingDock uses Next.js Link');

  const chatInput = readWeb('components/ui/ai-chat-input.tsx');
  assert.ok(chatInput.includes('e.nativeEvent.isComposing || e.keyCode === 229'), 'AiChatInput guards IME composition Enter');
}

// 9. AgentsPage BASE_PATH + CopyButton showLabel + DialogBody; Settings split save; not-found spacing; 5 locales
{
  const agents = readWeb('app/(main)/agents/page.tsx');
  assert.ok(agents.includes('`${window.location.origin}${BASE_PATH}`'), 'AgentsPage includes BASE_PATH in default baseUrl');
  assert.ok(agents.includes('size="sm"') && agents.includes('showLabel'), 'AgentsPage CopyButton shows label');
  assert.ok(!agents.includes('<DialogBody className="space-y-'), 'AgentsPage wraps inner div inside DialogBody');

  const settings = readWeb('app/(main)/settings/layout.tsx');
  assert.ok(settings.includes('async function saveBannedModels()'), 'Settings separates banned_models save');
  assert.ok(
    !settings.includes('disabled={Boolean(teamMaxConcurrencyEnv)}'),
    'Settings allows panel hot-override of team_max_concurrency even when QD_TEAM_MAX_CONCURRENCY env is set',
  );
  assert.ok(
    settings.includes('team_max_concurrency: concPayload'),
    'Settings sends team_max_concurrency so panel can override or clear back to env/default',
  );

  const nf = readWeb('app/not-found.tsx');
  assert.ok(nf.includes('mr-[0.28em]'), 'not-found preserves word spacing for non-CJK locales');

  for (const loc of ['zh-CN.json', 'zh-TW.json', 'en.json', 'ja.json', 'ko.json']) {
    const data = JSON.parse(readWeb(`lib/i18n/locales/${loc}`));
    const acc = data.accounts;
    for (const k of ['importExportDesc', 'importAccountDesc', 'exportAccountDesc', 'exportConfirmTitle']) {
      assert.ok(!/zip/i.test(String(acc[k] || '')), `${loc} accounts.${k} should not mention ZIP: ${acc[k]}`);
    }
  }
}

console.log('PASS: all Batch 3 WebUI regression checks passed');
