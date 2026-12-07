/** Keep each HTTP batch small (<= 12 combos, <= 4 accounts, <= 6 models) so requests finish well within timeout and stream progress smoothly. */
export function planProbeBatches(accounts: string[], models: string[]) {
  const MAX_COMBOS = 12;
  const MAX_MODELS = 6;
  const MAX_ACCOUNTS = 4;
  const batches: {accounts: string[]; models: string[]}[] = [];
  for (let m = 0; m < models.length; m += MAX_MODELS) {
    const modelBatch = models.slice(m, m + MAX_MODELS);
    const accountCount = Math.max(1, Math.min(MAX_ACCOUNTS, Math.floor(MAX_COMBOS / modelBatch.length)));
    for (let a = 0; a < accounts.length; a += accountCount) {
      batches.push({accounts: accounts.slice(a, a + accountCount), models: modelBatch});
    }
  }
  return batches;
}
