/**
 * 轻量行内 Markdown 解析器：只处理 `**加粗**` 与 `` `代码` ``。
 *
 * 相比旧版 `text.split(/(\*\*[^*]+\*\*|`[^`]+`)/g)`：
 * - 支持在 `**加粗**` 内部嵌套 `` `代码` ``（例如 `**对齐 \`qodercli 1.1.107\` 协议**`）；
 * - 扫描加粗结束符时原子跳过成对 `` `...` ``，避免代码片段内的 `*` / `**` 截断加粗
 *   （例如 ``**`0*` + 「空额度」**``）；
 * - 允许加粗段内出现单个 `*`，未闭合或空的分隔符均按纯文本降级，线性 O(n) 扫描不丢字符。
 */

export type InlineTextNode = {type: 'text'; text: string};
export type InlineCodeNode = {type: 'code'; text: string};
export type InlineBoldChild = InlineTextNode | InlineCodeNode;
export type InlineBoldNode = {type: 'bold'; children: InlineBoldChild[]};
export type InlineMarkdownNode = InlineTextNode | InlineCodeNode | InlineBoldNode;

function pushText<T extends InlineMarkdownNode>(out: T[], chunk: string): void {
  if (!chunk) return;
  const last = out[out.length - 1];
  if (last && last.type === 'text') {
    last.text += chunk;
  } else {
    out.push({type: 'text', text: chunk} as T);
  }
}

/** 仅解析行内 `` `code` ``（用于 `**加粗**` 内部）。 */
function parseInlineCode(text: string): InlineBoldChild[] {
  const out: InlineBoldChild[] = [];
  let i = 0;
  let plainStart = 0;

  while (i < text.length) {
    if (text[i] === '`') {
      const close = text.indexOf('`', i + 1);
      if (close > i + 1) {
        pushText(out, text.slice(plainStart, i));
        out.push({type: 'code', text: text.slice(i + 1, close)});
        i = close + 1;
        plainStart = i;
        continue;
      }
      if (close === i + 1) {
        i = close + 1;
        continue;
      }
      break;
    }
    i += 1;
  }

  pushText(out, text.slice(plainStart));
  return out;
}

/**
 * 从 `from`（紧随起始 `**` 之后）查找匹配的结束 `**`。
 * 会原子跳过成对的 `` `...` ``，避免代码片段里的 `*` 或 `**` 误闭合加粗。
 */
function findClosingBold(text: string, from: number): number {
  let j = from;
  while (j < text.length) {
    if (text[j] === '`') {
      const close = text.indexOf('`', j + 1);
      if (close > j + 1) {
        j = close + 1;
        continue;
      }
      if (close === j + 1) {
        j = close + 1;
        continue;
      }
      j += 1;
      continue;
    }
    if (text[j] === '*' && text[j + 1] === '*') {
      return j > from ? j : -1;
    }
    j += 1;
  }
  return -1;
}

export function parseInlineMarkdown(text: string): InlineMarkdownNode[] {
  if (!text) return [];
  const out: InlineMarkdownNode[] = [];
  let i = 0;
  let plainStart = 0;

  while (i < text.length) {
    if (text[i] === '`') {
      const close = text.indexOf('`', i + 1);
      if (close > i + 1) {
        pushText(out, text.slice(plainStart, i));
        out.push({type: 'code', text: text.slice(i + 1, close)});
        i = close + 1;
        plainStart = i;
        continue;
      }
      if (close === i + 1) {
        i = close + 1;
        continue;
      }
      i += 1;
      continue;
    }

    if (text[i] === '*' && text[i + 1] === '*') {
      const close = findClosingBold(text, i + 2);
      if (close !== -1) {
        pushText(out, text.slice(plainStart, i));
        out.push({type: 'bold', children: parseInlineCode(text.slice(i + 2, close))});
        i = close + 2;
        plainStart = i;
        continue;
      }
      i += 2;
      continue;
    }

    i += 1;
  }

  pushText(out, text.slice(plainStart));
  return out;
}
