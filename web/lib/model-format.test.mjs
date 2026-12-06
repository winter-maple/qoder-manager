/**
 * 模型中心格式化与标题解析的行为测试（`web/lib/model-format.ts`）。
 *
 * 跑法（Node >= 22.6）：
 *     node --experimental-strip-types web/lib/model-format.test.mjs
 */
import {formatTokenCount, resolveModelTitles} from './model-format.ts';

let pass = 0;
const ok = (cond, label, detail = '') => {
  if (!cond) {
    console.error(`  FAIL  ${label}${detail ? ' -- ' + detail : ''}`);
    process.exitCode = 1;
    return;
  }
  pass += 1;
  console.log(`  ok  ${label}${detail ? ' -- ' + detail : ''}`);
};

console.log('formatTokenCount：十进制官方窗口（Qoder context_config）');
{
  ok(formatTokenCount(1_000_000) === '1M', '1,000,000 -> 1M', formatTokenCount(1_000_000));
  ok(formatTokenCount(2_000_000) === '2M', '2,000,000 -> 2M', formatTokenCount(2_000_000));
  ok(formatTokenCount(1_500_000) === '1.5M', '1,500,000 -> 1.5M', formatTokenCount(1_500_000));
  ok(formatTokenCount(400_000) === '400K', '400,000 -> 400K', formatTokenCount(400_000));
  ok(formatTokenCount(200_000) === '200K', '200,000 -> 200K', formatTokenCount(200_000));
  ok(formatTokenCount(180_000) === '180K', '180,000 -> 180K', formatTokenCount(180_000));
  ok(formatTokenCount(272_000) === '272K', '272,000 -> 272K', formatTokenCount(272_000));
  ok(formatTokenCount(128_000) === '128K', '128,000 -> 128K', formatTokenCount(128_000));
}

console.log('formatTokenCount：二进制幂窗口兼容');
{
  ok(formatTokenCount(1_048_576) === '1M', '1,048,576 -> 1M', formatTokenCount(1_048_576));
  ok(formatTokenCount(2_097_152) === '2M', '2,097,152 -> 2M', formatTokenCount(2_097_152));
  ok(formatTokenCount(131_072) === '128K', '131,072 -> 128K', formatTokenCount(131_072));
  ok(formatTokenCount(262_144) === '256K', '262,144 -> 256K', formatTokenCount(262_144));
  ok(formatTokenCount(65_536) === '64K', '65,536 -> 64K', formatTokenCount(65_536));
  ok(formatTokenCount(32_768) === '32K', '32,768 -> 32K', formatTokenCount(32_768));
}

console.log('formatTokenCount：边界与空值');
{
  ok(formatTokenCount(0) === '—', '0 -> —');
  ok(formatTokenCount(-1) === '—', '-1 -> —');
  ok(formatTokenCount(null) === '—', 'null -> —');
  ok(formatTokenCount(undefined) === '—', 'undefined -> —');
  ok(formatTokenCount(Number.NaN) === '—', 'NaN -> —');
  ok(formatTokenCount(512) === '512', '512 -> 512');
}

console.log('resolveModelTitles：去重与中文本地化名');
{
  const uZh = resolveModelTitles({id: 'Ultimate', name: 'Ultimate', name_local: '极致'}, 'zh-CN');
  ok(uZh.primary === '极致' && uZh.secondary === 'Ultimate', '中文界面显示 极致 / Ultimate', JSON.stringify(uZh));

  const uEn = resolveModelTitles({id: 'Ultimate', name: 'Ultimate', name_local: '极致'}, 'en');
  ok(uEn.primary === 'Ultimate' && uEn.secondary === '', '英文界面不重复展示 Ultimate', JSON.stringify(uEn));

  const s = resolveModelTitles({id: 'Sonus', name: 'Sonus', name_local: ''}, 'zh-CN');
  ok(s.primary === 'Sonus' && s.secondary === '', '同名不重复渲染 Sonus / Sonus', JSON.stringify(s));

  const custom = resolveModelTitles({id: 'qmodel_38max', name: 'Qwen3.8-Max', name_local: ''}, 'en');
  ok(custom.primary === 'Qwen3.8-Max' && custom.secondary === 'qmodel_38max', '名称与 ID 不同时保留双行', JSON.stringify(custom));
}

if (process.exitCode) {
  console.error('\n有断言未通过');
} else {
  console.log(`\nall passed（${pass} 条）`);
}
