'use client';

import Link from 'next/link';
import type {ReactNode} from 'react';
import {motion} from 'motion/react';

import {useT} from '@/lib/i18n/provider';
import {cn} from '@/lib/utils';

export type SectionTabItem = {
  /** 站内绝对路径。`Link` 自己处理 basePath 与 export 模式的尾斜杠 */
  href: string;
  label: string;
  icon?: ReactNode;
};

const PILL_SPRING = {type: 'spring' as const, bounce: 0, duration: 0.28};

export function SectionTabs({
  items,
  active,
  className,
}: {
  items: SectionTabItem[];
  /** 当前项（与某项的 href 相等）。由调用方给，不读路由——见下方说明 */
  active: string;
  className?: string;
}) {
  const t = useT();
  const groupLayoutId = `section-tab-pill:${items.map((i) => i.href).join('|')}`;

  return (
    <nav
      data-slot="section-tabs"
      aria-label={t('nav.sectionTabs')}
      className={cn(
          'inline-flex h-auto w-fit items-center justify-center gap-1 rounded-full bg-muted p-1 text-muted-foreground',
          className,
      )}
    >
      {items.map((item) => {
        const isActive = item.href === active;
        return (
          <Link
            key={item.href}
            href={item.href}
            data-slot="section-tab"
            data-active={isActive ? 'true' : 'false'}
            aria-current={isActive ? 'page' : undefined}
            className={cn(
                'relative inline-flex items-center justify-center gap-1.5 whitespace-nowrap rounded-full px-3 py-1.5 text-xs font-medium transition-colors',
                'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2',
                isActive ? 'text-foreground' : 'hover:text-foreground',
            )}
          >
            {isActive && (
              <motion.span
                layoutId={groupLayoutId}
                transition={PILL_SPRING}
                aria-hidden="true"
                className="pointer-events-none absolute inset-0 rounded-full bg-white shadow-sm dark:bg-white/[0.1]"
              />
            )}
            <span className="relative z-10 inline-flex items-center gap-1.5">
              {item.icon}
              {item.label}
            </span>
          </Link>
        );
      })}
    </nav>
  );
}
