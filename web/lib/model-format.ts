/**
 * 模型中心的纯格式化与标题解析工具。
 *
 * 与 `model-free.ts` 同规矩：不引入任何运行时 import（只有 `import type`），
 * 方便 `web/lib/*.test.mjs` 直接在 Node 下做单元测试。
 */
import type {CatalogModel} from './types';

/**
 * 格式化 token 数量（兼容十进制官方窗口与二进制幂窗口）：
 * - 十进制（Qoder 官方 context_config）：200000 → 200K，400000 → 400K，1000000 → 1M，180000 → 180K
 * - 二进制（1024 幂）：131072 → 128K，262144 → 256K，1048576 → 1M
 * - 0 / 非正数 / 非有限数 → —
 */
export function formatTokenCount(n: number | null | undefined): string {
  if (typeof n !== 'number' || !Number.isFinite(n) || n <= 0) return '—';
  if (n >= 1048576 && n % 1048576 === 0) {
    return `${n / 1048576}M`;
  }
  if (n >= 1_000_000) {
    const m = n / 1_000_000;
    return `${Number.isInteger(m) ? m : Number(m.toFixed(1))}M`;
  }
  if (n >= 1024 && n % 1024 === 0 && n % 1000 !== 0) {
    return `${n / 1024}K`;
  }
  if (n >= 1000) {
    return `${Math.round(n / 1000)}K`;
  }
  return String(Math.round(n));
}

/**
 * 解析模型行的主标题与副标题（API model id），避免 `Sonus / Sonus` 这类无意义重复。
 * 中文界面下优先用官方本地化名（如 极致 / Ultimate、快速 / Fast、经济 / Efficient）。
 */
export function resolveModelTitles(
  model: Pick<CatalogModel, 'id' | 'name' | 'name_local'>,
  locale?: string,
): {primary: string; secondary: string} {
  const id = (model.id || '').trim();
  const name = (model.name || '').trim();
  const local = (model.name_local || '').trim();
  const isZh = typeof locale === 'string' && locale.toLowerCase().startsWith('zh');

  if (isZh && local && local !== id) {
    return {primary: local, secondary: id};
  }
  if (name && name !== id) {
    return {primary: name, secondary: id};
  }
  return {primary: id || name, secondary: ''};
}
