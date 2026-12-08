import {Fragment} from 'react';

import {parseInlineMarkdown} from '@/lib/inline-markdown';

const CODE_CLASS = 'rounded bg-muted px-1 py-0.5 font-mono text-[11px]';

/**
 * 更新日志与「本次更新」弹窗共用的行内渲染组件。
 * 支持 `**加粗**`、`` `代码` `` 以及加粗内嵌套代码片段，不引入重型 markdown 依赖。
 */
export function ChangelogInlineText({text}: {text: string}) {
  const nodes = parseInlineMarkdown(text);
  return (
    <>
      {nodes.map((node, i) => {
        if (node.type === 'bold') {
          return (
            <strong key={i} className="font-medium text-foreground">
              {node.children.map((child, j) =>
                child.type === 'code' ? (
                  <code key={j} className={CODE_CLASS}>
                    {child.text}
                  </code>
                ) : (
                  <Fragment key={j}>{child.text}</Fragment>
                ),
              )}
            </strong>
          );
        }
        if (node.type === 'code') {
          return (
            <code key={i} className={CODE_CLASS}>
              {node.text}
            </code>
          );
        }
        return <Fragment key={i}>{node.text}</Fragment>;
      })}
    </>
  );
}
