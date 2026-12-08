/**
 * `web/lib/inline-markdown.ts` 行为与集成回归测试。
 *
 * 跑法（Node >= 22.6）：
 *     node --experimental-strip-types --test web/lib/inline-markdown.test.mjs
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import {describe, it} from 'node:test';
import {fileURLToPath} from 'node:url';

import {parseInlineMarkdown} from './inline-markdown.ts';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const WEB = path.resolve(HERE, '..');
const REPO = path.resolve(WEB, '..');
const readWeb = (rel) => fs.readFileSync(path.join(WEB, rel), 'utf8');

describe('parseInlineMarkdown', () => {
  it('handles empty and plain strings', () => {
    assert.deepEqual(parseInlineMarkdown(''), []);
    assert.deepEqual(parseInlineMarkdown('纯文本 normal text'), [
      {type: 'text', text: '纯文本 normal text'},
    ]);
  });

  it('parses standalone bold and inline code', () => {
    assert.deepEqual(parseInlineMarkdown('更新 **v1.0.16** 的 `qoder_sign.py` 默认值'), [
      {type: 'text', text: '更新 '},
      {type: 'bold', children: [{type: 'text', text: 'v1.0.16'}]},
      {type: 'text', text: ' 的 '},
      {type: 'code', text: 'qoder_sign.py'},
      {type: 'text', text: ' 默认值'},
    ]);
  });

  it('parses inline code nested inside bold headings (v1.0.16 regression)', () => {
    assert.deepEqual(
      parseInlineMarkdown('**对齐 `qodercli 1.1.107` 协议与防误冷却优化**：'),
      [
        {
          type: 'bold',
          children: [
            {type: 'text', text: '对齐 '},
            {type: 'code', text: 'qodercli 1.1.107'},
            {type: 'text', text: ' 协议与防误冷却优化'},
          ],
        },
        {type: 'text', text: '：'},
      ],
    );

    assert.deepEqual(
      parseInlineMarkdown('**全仓品牌与发布产物统一更名为 `qoder2api`**：'),
      [
        {
          type: 'bold',
          children: [
            {type: 'text', text: '全仓品牌与发布产物统一更名为 '},
            {type: 'code', text: 'qoder2api'},
          ],
        },
        {type: 'text', text: '：'},
      ],
    );

    assert.deepEqual(
      parseInlineMarkdown('**`/credits/probe` 在老版本网关上 404**：`GET` 与 `POST`'),
      [
        {
          type: 'bold',
          children: [
            {type: 'code', text: '/credits/probe'},
            {type: 'text', text: ' 在老版本网关上 404'},
          ],
        },
        {type: 'text', text: '：'},
        {type: 'code', text: 'GET'},
        {type: 'text', text: ' 与 '},
        {type: 'code', text: 'POST'},
      ],
    );
  });

  it('keeps asterisks inside inline code atomic both standalone and inside bold', () => {
    assert.deepEqual(
      parseInlineMarkdown('显示 **`0*` + 「空额度」** 与 `api*.qoder.sh`'),
      [
        {type: 'text', text: '显示 '},
        {
          type: 'bold',
          children: [
            {type: 'code', text: '0*'},
            {type: 'text', text: ' + 「空额度」'},
          ],
        },
        {type: 'text', text: ' 与 '},
        {type: 'code', text: 'api*.qoder.sh'},
      ],
    );

    assert.deepEqual(
      parseInlineMarkdown('`**not bold**` and **`**` inside bold**'),
      [
        {type: 'code', text: '**not bold**'},
        {type: 'text', text: ' and '},
        {
          type: 'bold',
          children: [
            {type: 'code', text: '**'},
            {type: 'text', text: ' inside bold'},
          ],
        },
      ],
    );
  });

  it('allows single literal asterisks inside bold text', () => {
    assert.deepEqual(parseInlineMarkdown('**3 * 4 = 12**'), [
      {type: 'bold', children: [{type: 'text', text: '3 * 4 = 12'}]},
    ]);
  });

  it('gracefully degrades unclosed or empty delimiters without dropping text', () => {
    assert.deepEqual(parseInlineMarkdown('**unclosed `code` tail'), [
      {type: 'text', text: '**unclosed '},
      {type: 'code', text: 'code'},
      {type: 'text', text: ' tail'},
    ]);

    assert.deepEqual(parseInlineMarkdown('unclosed ` before **bold**'), [
      {type: 'text', text: 'unclosed ` before '},
      {type: 'bold', children: [{type: 'text', text: 'bold'}]},
    ]);

    assert.deepEqual(parseInlineMarkdown('**** and `` and `ok`'), [
      {type: 'text', text: '**** and `` and '},
      {type: 'code', text: 'ok'},
    ]);

    assert.deepEqual(parseInlineMarkdown('**a `` `b` c**'), [
      {
        type: 'bold',
        children: [
          {type: 'text', text: 'a `` '},
          {type: 'code', text: 'b'},
          {type: 'text', text: ' c'},
        ],
      },
    ]);
  });

  it('renders current CHANGELOG v1.0.16 items without leaked backticks or bold markers', () => {
    const changelog = fs.readFileSync(path.join(REPO, 'CHANGELOG.md'), 'utf8');
    const v16Match = changelog.match(/## v1\.0\.16[\s\S]*?(?=\r?\n## v1\.0\.15)/);
    assert.ok(v16Match, 'CHANGELOG.md should contain v1.0.16 section');

    const items = v16Match[0]
      .split(/\r?\n/)
      .map((line) => line.match(/^\s*[-*]\s+(.+)$/)?.[1]?.trim())
      .filter(Boolean);
    assert.ok(items.length >= 2, 'v1.0.16 should have changelog bullet items');

    for (const item of items) {
      const nodes = parseInlineMarkdown(item);
      for (const node of nodes) {
        if (node.type === 'text') {
          assert.ok(!node.text.includes('`'), `unexpected raw backtick in text node: ${node.text}`);
          assert.ok(!node.text.includes('**'), `unexpected raw ** in text node: ${node.text}`);
        } else if (node.type === 'bold') {
          for (const child of node.children) {
            if (child.type === 'text') {
              assert.ok(!child.text.includes('`'), `unexpected raw backtick inside bold text: ${child.text}`);
            }
          }
        }
      }
    }
  });

  it('wires ChangelogPanel, WhatsNewDialog, and RichText to the shared parser', () => {
    const shared = readWeb('components/common/settings/ChangelogInlineText.tsx');
    const changelogPanel = readWeb('components/common/settings/ChangelogPanel.tsx');
    const whatsNew = readWeb('components/common/layout/WhatsNewDialog.tsx');
    const richText = readWeb('lib/i18n/rich-text.tsx');

    assert.ok(shared.includes("from '@/lib/inline-markdown'"));
    assert.ok(changelogPanel.includes('ChangelogInlineText'));
    assert.ok(whatsNew.includes('ChangelogInlineText'));
    assert.ok(richText.includes("from '@/lib/inline-markdown'"));

    for (const [name, src] of [
      ['ChangelogPanel.tsx', changelogPanel],
      ['WhatsNewDialog.tsx', whatsNew],
      ['rich-text.tsx', richText],
    ]) {
      assert.ok(
        !src.includes('(\\*\\*[^*]+\\*\\*|`[^`]+`)'),
        `${name} should not use legacy non-nested split regex`,
      );
    }
  });
});
