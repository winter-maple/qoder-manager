export type CheckinNoticeLevel = 'ok' | 'info' | 'warn' | 'err';

export interface CheckinResultRow {
  uid?: string;
  nickname?: string;
  ok?: boolean;
  state?: string;
  already?: boolean;
  skipped?: boolean;
  earned_credit?: number;
  message?: string;
  next_available_at?: number | null;
  next_available_note?: string | null;
}

export interface CheckinAllPayload {
  total?: number;
  succeeded?: number;
  already?: number;
  no_credit?: number;
  failed?: number;
  skipped?: number;
  skip_tasks?: number;
  credit_added?: number;
  next_available_at?: number | null;
  next_available_note?: string | null;
  results?: CheckinResultRow[];
}

export interface SingleCheckinPayload {
  ok?: boolean;
  code?: number;
  state?: string;
  already?: boolean;
  earned_credit?: number;
  message?: string;
  credits?: number | null;
  next_available_at?: number | null;
  next_available_note?: string | null;
}

export interface CheckinFeedback {
  level: CheckinNoticeLevel;
  title: string;
  description?: string;
}

function rowLabel(row: CheckinResultRow): string {
  const name = (row.nickname || row.uid?.slice(0, 8) || '').trim();
  const msg = (row.message || '').trim();
  if (name && msg) return `${name}: ${msg}`;
  return msg || name;
}

function isRowFailed(row: CheckinResultRow): boolean {
  return row.ok === false || row.state === 'failed';
}

function isRowClaimed(row: CheckinResultRow): boolean {
  if (isRowFailed(row)) return false;
  return Number(row.earned_credit || 0) > 0 || row.state === 'claimed';
}

function isRowAlready(row: CheckinResultRow): boolean {
  if (isRowFailed(row) || isRowClaimed(row)) return false;
  const st = String(row.state || '').toLowerCase();
  return row.already === true || st === 'already_claimed' || st === 'already' || st === 'blocked';
}

function pickNextNote(r: {next_available_note?: string | null; results?: CheckinResultRow[]}): string {
  if (r.next_available_note) return String(r.next_available_note);
  for (const row of r.results || []) {
    if (row.next_available_note) return String(row.next_available_note);
  }
  return '';
}

function joinDetails(rows: CheckinResultRow[], maxItems = 2): string {
  const texts = rows.map(rowLabel).filter(Boolean);
  if (texts.length === 0) return '';
  if (texts.length <= maxItems) return texts.join('；');
  return `${texts.slice(0, maxItems).join('；')} 等 ${texts.length} 个账号`;
}

/**
 * 将批量签到接口结果映射为准确的用户提示级别与文案。
 *
 * 原则：
 *   · 只有真实新增积分（earned > 0 / state='claimed'）才报绿色成功；
 *   · 本轮已签到（already / already_claimed）报中性提示并附下次 10:00（UTC+8）窗口；
 *   · 上游未报错但未新增积分（no_credit）报警告并透出原因，绝不写成「签到成功」；
 *   · 失败报错误或部分警告。
 */
export function classifyCheckinAllResult(r: CheckinAllPayload): CheckinFeedback {
  const rows = Array.isArray(r.results) ? r.results : [];
  const claimedRows = rows.filter(isRowClaimed);
  const alreadyRows = rows.filter(isRowAlready);
  const failedRows = rows.filter(isRowFailed);
  const noCreditRows = rows.filter((x) => !isRowFailed(x) && !isRowClaimed(x) && !isRowAlready(x));

  const earned = typeof r.credit_added === 'number'
    ? r.credit_added
    : rows.reduce((sum, x) => sum + Math.max(0, Number(x.earned_credit || 0)), 0);
  const claimedCount = Math.max(claimedRows.length, Number(r.succeeded || 0));
  const alreadyCount = Math.max(alreadyRows.length, Number(r.already || 0));
  const noCreditCount = Math.max(noCreditRows.length, Number(r.no_credit || 0));
  const failedCount = Math.max(failedRows.length, Number(r.failed || 0));
  const skippedCount = Number(r.skipped || 0);
  const skipTasksCount = Number(r.skip_tasks || 0);
  const nextNote = pickNextNote(r);

  const suffixParts: string[] = [];
  if (alreadyCount > 0 && (claimedCount > 0 || noCreditCount > 0 || failedCount > 0)) {
    suffixParts.push(`另有 ${alreadyCount} 个本轮已签`);
  }
  if (skippedCount > 0) suffixParts.push(`另有 ${skippedCount} 个不可签到`);
  if (skipTasksCount > 0) suffixParts.push(`另有 ${skipTasksCount} 个已设置不参与任务`);
  const suffix = suffixParts.length ? `（${suffixParts.join('，')}）` : '';

  if (earned > 0 || claimedCount > 0) {
    const detail = joinDetails(claimedRows.length ? claimedRows : rows);
    if (failedCount > 0 || noCreditCount > 0) {
      const parts = [`到账 ${claimedCount} 个`];
      if (noCreditCount > 0) parts.push(`无新增 ${noCreditCount} 个`);
      if (failedCount > 0) parts.push(`失败 ${failedCount} 个`);
      const issueDetail = joinDetails([...failedRows, ...noCreditRows]);
      return {
        level: 'warn',
        title: `签到部分完成 +${earned} Credits`,
        description: `${parts.join(' · ')}${suffix}${issueDetail ? `；${issueDetail}` : ''}`,
      };
    }
    return {
      level: 'ok',
      title: `签到成功 +${earned} Credits`,
      description: `${detail || `${claimedCount} 个账号领取成功`}${suffix}`,
    };
  }

  if (failedCount > 0) {
    const detail = joinDetails(failedRows);
    return {
      level: 'err',
      title: `签到失败（${failedCount} 个账号）`,
      description: `${detail || '请查看「任务」页日志排查原因'}${suffix}`,
    };
  }

  if (noCreditCount > 0) {
    const detail = joinDetails(noCreditRows) || '当前账号暂无可领取的官方活动';
    return {
      level: 'warn',
      title: '本次未新增积分（+0 Credits）',
      description: `${detail}${nextNote ? `；下次可签到 ${nextNote}` : ''}${suffix}`,
    };
  }

  if (alreadyCount > 0) {
    const detail = joinDetails(alreadyRows) || `${alreadyCount} 个账号本轮已签到`;
    return {
      level: 'info',
      title: '本轮已签到（+0 Credits）',
      description: `${detail}${nextNote ? `；下次可签到 ${nextNote}` : '；每日 10:00（UTC+8）刷新'}${suffix}`,
    };
  }

  return {
    level: 'info',
    title: '没有可签到的账号',
    description: suffixParts.length ? suffixParts.join('，') : undefined,
  };
}

/** 将单账号签到接口结果映射为准确的用户提示级别与文案。 */
export function classifySingleCheckinResult(res: SingleCheckinPayload): CheckinFeedback {
  const earned = Math.max(0, Number(res.earned_credit || 0));
  const state = String(res.state || '').toLowerCase();
  const msg = (res.message || '').trim();
  const nextNote = (res.next_available_note || '').trim();

  if (res.ok === false || state === 'failed') {
    return {
      level: 'err',
      title: '签到失败',
      description: msg || undefined,
    };
  }

  if (earned > 0 || state === 'claimed') {
    return {
      level: 'ok',
      title: `签到成功 +${earned} Credits`,
      description: msg || undefined,
    };
  }

  if (res.already === true || state === 'already_claimed' || state === 'already' || state === 'blocked') {
    const base = msg || '本轮活动奖励已领取';
    return {
      level: 'info',
      title: '本轮已签到（+0 Credits）',
      description: nextNote ? `${base}；下次可签到 ${nextNote}` : base,
    };
  }

  const base = msg || '当前账号暂无可领取的官方活动';
  return {
    level: 'warn',
    title: '本次未新增积分（+0 Credits）',
    description: nextNote ? `${base}；下次可签到 ${nextNote}` : base,
  };
}

export interface ActivityStatRow {
  ok?: boolean;
  amount?: number;
  outcome?: string;
}

export interface ActivityStats {
  total: number;
  claimed: number;
  already: number;
  noCredit: number;
  failed: number;
  earnedTotal: number;
}

/** 汇总动作流水：严格区分真实到账（claimed）、本轮已领（already）、无新增与失败。 */
export function summarizeActivityStats(rows: readonly ActivityStatRow[]): ActivityStats {
  let claimed = 0;
  let already = 0;
  let noCredit = 0;
  let failed = 0;
  let earnedTotal = 0;
  for (const row of rows || []) {
    if (!row.ok) {
      failed += 1;
      continue;
    }
    const amt = Math.max(0, Number(row.amount || 0));
    const outcome = String(row.outcome || '').toLowerCase();
    if (amt > 0 || outcome === 'claimed' || outcome === 'claimed_now') {
      claimed += 1;
      earnedTotal += amt;
    } else if (outcome === 'already_claimed' || outcome === 'already' || outcome === 'blocked') {
      already += 1;
    } else {
      noCredit += 1;
    }
  }
  return {
    total: (rows || []).length,
    claimed,
    already,
    noCredit,
    failed,
    earnedTotal,
  };
}
