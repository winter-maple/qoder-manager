import {
  classifyCheckinAllResult,
  classifySingleCheckinResult,
  summarizeActivityStats,
} from './checkin-feedback.ts';

let failed = 0;

function check(name, cond, detail = '') {
  if (cond) {
    console.log(`  ok  ${name}`);
  } else {
    console.log(`  FAIL ${name}${detail ? ` -> ${detail}` : ''}`);
    failed += 1;
  }
}

// 1. Real credit claim -> ok + amount
{
  const fb = classifyCheckinAllResult({
    total: 1,
    succeeded: 1,
    already: 0,
    no_credit: 0,
    failed: 0,
    credit_added: 100,
    results: [
      {
        nickname: 'demo-user',
        ok: true,
        state: 'claimed',
        earned_credit: 100,
        message: '活动领取成功 +100 Credits（每天领 100 Credits）',
      },
    ],
  });
  check('claimed +100 -> ok level', fb.level === 'ok', JSON.stringify(fb));
  check('claimed +100 -> title shows +100 Credits', fb.title.includes('+100 Credits'), fb.title);
  check('claimed +100 -> description includes account detail', Boolean(fb.description?.includes('demo-user')), fb.description);
}

// 2. Pre-10:00 already_claimed (+0) -> info (NEVER ok claiming fresh success), shows next 10:00 window
{
  const fb = classifyCheckinAllResult({
    total: 0,
    succeeded: 0,
    already: 1,
    no_credit: 0,
    failed: 0,
    credit_added: 0,
    next_available_note: '12-05 10:00（UTC+8）',
    results: [
      {
        nickname: 'demo-user',
        ok: true,
        state: 'already_claimed',
        already: true,
        earned_credit: 0,
        message: '今日活动奖励已领取（每天领 100 Credits）',
        next_available_note: '12-05 10:00（UTC+8）',
      },
    ],
  });
  check('already_claimed +0 -> info level (not ok)', fb.level === 'info', JSON.stringify(fb));
  check('already_claimed +0 -> title says +0 Credits', fb.title.includes('+0 Credits'), fb.title);
  check('already_claimed +0 -> description includes next 10:00 window', Boolean(fb.description?.includes('12-05 10:00（UTC+8）')), fb.description);
}

// 3. no_credit (+0, e.g. showCampaign=false) -> warn (NEVER ok!), surfaces upstream reason
{
  const fb = classifyCheckinAllResult({
    total: 1,
    succeeded: 0,
    already: 0,
    no_credit: 1,
    failed: 0,
    credit_added: 0,
    next_available_note: '12-06 10:00（UTC+8）',
    results: [
      {
        nickname: 'demo-user',
        ok: true,
        state: 'no_credit',
        already: false,
        earned_credit: 0,
        message: '当前账号暂无可领取的官方活动',
      },
    ],
  });
  check('no_credit +0 -> warn level (never ok)', fb.level === 'warn', JSON.stringify(fb));
  check('no_credit +0 -> title mentions +0 Credits', fb.title.includes('+0 Credits'), fb.title);
  check('no_credit +0 -> description surfaces reason and next window',
    Boolean(fb.description?.includes('暂无可领取') && fb.description?.includes('12-06 10:00（UTC+8）')),
    fb.description);
}

// 4. Failed -> err level with error message
{
  const fb = classifyCheckinAllResult({
    total: 1,
    succeeded: 0,
    already: 0,
    no_credit: 0,
    failed: 1,
    credit_added: 0,
    results: [
      {
        nickname: 'acct-a',
        ok: false,
        state: 'failed',
        earned_credit: 0,
        message: '风控拦截（RISK_BLOCKED）',
      },
    ],
  });
  check('failed -> err level', fb.level === 'err', JSON.stringify(fb));
  check('failed -> description includes error detail', Boolean(fb.description?.includes('RISK_BLOCKED')), fb.description);
}

// 5. Partial: 1 claimed + 1 no_credit -> warn with +100
{
  const fb = classifyCheckinAllResult({
    total: 2,
    succeeded: 1,
    already: 0,
    no_credit: 1,
    failed: 0,
    credit_added: 100,
    results: [
      {nickname: 'a', ok: true, state: 'claimed', earned_credit: 100, message: '活动领取成功 +100 Credits'},
      {nickname: 'b', ok: true, state: 'no_credit', earned_credit: 0, message: '当前账号暂无可领取的官方活动'},
    ],
  });
  check('partial claimed + no_credit -> warn level', fb.level === 'warn', JSON.stringify(fb));
  check('partial claimed + no_credit -> title includes +100 Credits', fb.title.includes('+100 Credits'), fb.title);
}

// 6. Single checkin outcomes
{
  const okFb = classifySingleCheckinResult({
    ok: true, state: 'claimed', earned_credit: 100, message: '活动领取成功 +100 Credits',
  });
  check('single claimed -> ok +100', okFb.level === 'ok' && okFb.title.includes('+100 Credits'), JSON.stringify(okFb));

  const alreadyFb = classifySingleCheckinResult({
    ok: true, state: 'already_claimed', already: true, earned_credit: 0,
    message: '今日活动奖励已领取（每天领 100 Credits）',
    next_available_note: '12-05 10:00（UTC+8）',
  });
  check('single already_claimed -> info + next window',
    alreadyFb.level === 'info' && Boolean(alreadyFb.description?.includes('12-05 10:00（UTC+8）')),
    JSON.stringify(alreadyFb));

  const ncFb = classifySingleCheckinResult({
    ok: true, state: 'no_credit', already: false, earned_credit: 0,
    message: '当前账号暂无可领取的官方活动',
    next_available_note: '12-06 10:00（UTC+8）',
  });
  check('single no_credit -> warn (never ok)',
    ncFb.level === 'warn' && Boolean(ncFb.description?.includes('暂无可领取')),
    JSON.stringify(ncFb));

  const errFb = classifySingleCheckinResult({
    ok: false, state: 'failed', earned_credit: 0, message: 'HTTP 403',
  });
  check('single failed -> err', errFb.level === 'err' && errFb.description === 'HTTP 403', JSON.stringify(errFb));
}

// 7. Activity summary splits claimed / already / noCredit / failed (never lumps already_claimed into claimed)
{
  const stats = summarizeActivityStats([
    {ok: true, amount: 0, outcome: 'already_claimed'},
    {ok: true, amount: 0, outcome: 'already_claimed'},
    {ok: true, amount: 100, outcome: 'claimed'},
    {ok: true, amount: 0, outcome: 'no_credit'},
    {ok: false, amount: 0, outcome: 'failed'},
  ]);
  check('activity stats total=5', stats.total === 5, JSON.stringify(stats));
  check('activity stats claimed=1, already=2, noCredit=1, failed=1, earned=100',
    stats.claimed === 1 && stats.already === 2 && stats.noCredit === 1 && stats.failed === 1 && stats.earnedTotal === 100,
    JSON.stringify(stats));
}

// 8. Custom i18n translator hooks localize titles, suffixes, and row messages
{
  const enMap = {
    'tasks.fbSuccessTitle': 'Check-in succeeded +{earned} Credits',
    'tasks.fbAlreadyTitle': 'Already checked in (+0 Credits)',
    'tasks.fbNextWindow': 'Next window: {note}',
    'common.listSeparator': ', ',
  };
  const enT = (k, p) => (enMap[k] || k).replace(/\{(\w+)\}/g, (_, n) => String(p?.[n] ?? ''));
  const trMsg = (s) => (s === '今日已签到' ? 'Already checked in today' : s);
  const fb = classifySingleCheckinResult(
    {ok: true, state: 'already_claimed', already: true, message: '今日已签到', next_available_note: '12-07 10:00'},
    {t: enT, translateMessage: trMsg},
  );
  check('localized single already_claimed -> English title & message',
    fb.title === 'Already checked in (+0 Credits)'
      && fb.description === 'Already checked in today · Next window: 12-07 10:00',
    JSON.stringify(fb));
}

if (failed > 0) {
  console.error(`\n${failed} failed`);
  process.exit(1);
}
console.log('\nall passed');
