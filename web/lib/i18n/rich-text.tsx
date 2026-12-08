import {Fragment} from 'react';

import {parseInlineMarkdown} from '@/lib/inline-markdown';

/**
 * 极简富文本：把译文里的 **加粗** 渲染成 <b>、`反引号` 渲染成 <code>，
 * 并支持在 **加粗** 内部嵌套 `反引号`。
 *
 * 为什么需要：像“国际版能力边界”这类提示语里有加粗强调，但各语言的语序
 * 不同，拆成多个 JSX 片段翻译必然出现语序错误。让译文自己决定强调位置，
 * 组件只负责渲染，翻译文件里也能一眼看出重点在哪。
 */
export function RichText({text, className}: {text: string; className?: string}) {
  const nodes = parseInlineMarkdown(text);
  return (
    <span className={className}>
      {nodes.map((node, index) => {
        if (node.type === 'bold') {
          return (
            <b key={index}>
              {node.children.map((child, childIndex) =>
                child.type === 'code' ? (
                  <code key={childIndex} className="font-mono">
                    {child.text}
                  </code>
                ) : (
                  <Fragment key={childIndex}>{child.text}</Fragment>
                ),
              )}
            </b>
          );
        }
        if (node.type === 'code') {
          return (
            <code key={index} className="font-mono">
              {node.text}
            </code>
          );
        }
        return <Fragment key={index}>{node.text}</Fragment>;
      })}
    </span>
  );
}
