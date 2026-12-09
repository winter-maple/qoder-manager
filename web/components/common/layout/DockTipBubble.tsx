'use client';

import {useCallback, useEffect, useState} from 'react';
import {ChevronRight} from 'lucide-react';
import {useT} from '@/lib/i18n/provider';
import {Button} from '@/components/ui/button';
import type {DockMode, DockViewport} from '@/components/common/layout/useDockPosition';

const DOCK_TIP_STORAGE_KEY = 'workbuddy-manager:dock-tip-dismissed';

export interface DockTipBubbleProps {
  mounted: boolean;
  dockViewport: DockViewport;
  dockMode: DockMode;
}

/** 首次进入时的底部导航栏操作提示气泡，支持点外部任意位置一键收起 */
export function DockTipBubble({mounted, dockViewport, dockMode}: DockTipBubbleProps) {
  const t = useT();
  const [showDockTip, setShowDockTip] = useState(false);
  const [dockTipStep, setDockTipStep] = useState(0);

  useEffect(() => {
    if (!mounted || typeof window === 'undefined') return;
    let dismissed = false;
    try {
      dismissed = window.localStorage.getItem(DOCK_TIP_STORAGE_KEY) === 'true';
    } catch {
      /* restricted storage */
    }
    if (!dismissed) {
      setShowDockTip(true);
    }
  }, [mounted]);

  const handleDismissDockTip = useCallback(() => {
    setShowDockTip(false);
    setDockTipStep(0);
    if (typeof window !== 'undefined') {
      try {
        window.localStorage.setItem(DOCK_TIP_STORAGE_KEY, 'true');
      } catch {
        /* restricted storage */
      }
    }
  }, []);

  const dockTipSteps = dockViewport === 'mobile'
    ? [
        t('dock.mobile1'),
        ...(dockMode === 'floating' ? [t('dock.mobile2')] : []),
        t('dock.mobile3'),
        t('dock.mobile4'),
      ]
    : [
        ...(dockMode === 'floating' ? [t('dock.desktop1')] : []),
        t('dock.desktop2'),
        t('dock.desktop3'),
      ];

  const handleNextDockTip = useCallback(() => {
    setDockTipStep((current) => {
      if (current >= dockTipSteps.length - 1) {
        handleDismissDockTip();
        return current;
      }
      return current + 1;
    });
  }, [dockTipSteps.length, handleDismissDockTip]);

  // 捕获阶段监听外部点击：点击底栏气泡以外任意位置立即收起
  useEffect(() => {
    if (!showDockTip || typeof document === 'undefined') return;
    const handlePointerDown = (event: PointerEvent) => {
      const target = event.target as HTMLElement | null;
      if (target?.closest('[data-slot=dock-tip]')) return;
      handleDismissDockTip();
    };
    document.addEventListener('pointerdown', handlePointerDown, true);
    return () => document.removeEventListener('pointerdown', handlePointerDown, true);
  }, [handleDismissDockTip, showDockTip]);

  if (!showDockTip) return null;

  return (
    <div
      data-dock-no-drag="true"
      data-slot="dock-tip"
      role="status"
      className="pointer-events-auto absolute bottom-full right-0 mb-2 w-[min(15rem,calc(100vw-2.5rem))] rounded-2xl border border-border/60 bg-background/95 px-2.5 py-2 text-left shadow-[0_18px_40px_rgba(15,23,42,0.12)] ring-1 ring-black/[0.03] backdrop-blur-sm md:left-1/2 md:right-auto md:mb-2.5 md:w-[17rem] md:-translate-x-1/2 md:px-3 dark:bg-background dark:shadow-[0_18px_40px_rgba(0,0,0,0.35)] dark:ring-white/[0.04]"
      onPointerDown={(event) => event.stopPropagation()}
      onPointerUp={(event) => event.stopPropagation()}
      onClick={(event) => event.stopPropagation()}
    >
      <div className="space-y-1.5">
        <div className="text-[10px] font-medium leading-4 text-foreground md:text-[11px]">
          {t('dock.tipTitle')}
        </div>
        <p className="text-[10px] leading-4 text-muted-foreground md:text-[11px]">
          {dockTipSteps[Math.min(dockTipStep, dockTipSteps.length - 1)]}
        </p>
        <div className="flex items-center justify-between gap-3">
          <div className="flex items-center gap-1.5">
            {dockTipSteps.map((_, index) => (
              <span
                key={index}
                className={`h-1.5 rounded-full transition-all ${index === dockTipStep ? 'w-4 bg-foreground/75' : 'w-1.5 bg-muted-foreground/25'}`}
              />
            ))}
          </div>
          <div className="flex items-center gap-0.5">
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className="h-5 rounded-full px-1 text-[10px] text-muted-foreground md:h-6 md:px-1.5 md:text-[11px]"
              onClick={handleDismissDockTip}
            >
              {t('dock.tipDismiss')}
            </Button>
            <Button
              type="button"
              variant="ghost"
              size="sm"
              aria-label={t('dock.tipNext')}
              title={t('dock.tipNext')}
              className="h-5 rounded-full px-1 text-[10px] text-muted-foreground md:h-6 md:px-1.5 md:text-[11px]"
              onClick={handleNextDockTip}
            >
              <ChevronRight className="size-3 md:size-3.5" />
            </Button>
          </div>
        </div>
      </div>
    </div>
  );
}
