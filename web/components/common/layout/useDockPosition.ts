'use client';

import {useCallback, useEffect, useRef, useState} from 'react';
import type React from 'react';

// v2：坐标语义由「左边缘」改为「水平中心」，旧版本存储的位置不再兼容
const DOCK_STORAGE_KEY = 'workbuddy-manager:dock-position-v2';
// 底栏位置模式：floating = 自由拖动（默认）；pinned = 固定底部居中、不可拖
const DOCK_MODE_STORAGE_KEY = 'workbuddy-manager:dock-mode';
const DOCK_MARGIN = 16;
const DOCK_LONG_PRESS_MS = 500;
const DOCK_DRAG_CANCEL_DISTANCE = 8;
const DOCK_DRAG_MOVE_EPSILON = 2;
const DOCK_CLICK_SUPPRESS_MS = 220;
const DOCK_INTERACTIVE_SELECTOR = 'a,button,input,textarea,select,[role="button"],[data-dock-no-drag="true"]';

export type DockViewport = 'desktop' | 'mobile';
export type DockMode = 'floating' | 'pinned';

export type DockPosition = {
  x: number;
  y: number;
};

type StoredDockPosition = DockPosition & {
  viewportWidth?: number;
  viewportHeight?: number;
};

type DockPositions = Partial<Record<DockViewport, StoredDockPosition>>;

/**
 * 底部浮动导航栏位置、悬浮/固定模式、视口缩放自适应与 500ms 长按拖拽物理逻辑。
 */
export function useDockPosition() {
  const [mounted, setMounted] = useState(false);
  const [dockViewport, setDockViewport] = useState<DockViewport>('desktop');
  const [dockPosition, setDockPosition] = useState<DockPosition | null>(null);
  const [dockMode, setDockMode] = useState<DockMode>('floating');

  const dockRef = useRef<HTMLDivElement>(null);
  const dockViewportRef = useRef<DockViewport>('desktop');
  const dockModeRef = useRef<DockMode>('floating');
  const dragOffsetRef = useRef({x: 0, y: 0});
  const dockPressTimerRef = useRef<number | null>(null);
  const pressStartRef = useRef({x: 0, y: 0});
  const pressCleanupRef = useRef<(() => void) | null>(null);
  const isDraggingRef = useRef(false);
  const dragMovedRef = useRef(false);
  const suppressClickUntilRef = useRef(0);

  const getViewport = useCallback((): DockViewport => (window.innerWidth >= 768 ? 'desktop' : 'mobile'), []);

  const readDockPositions = useCallback((): DockPositions => {
    if (typeof window === 'undefined') return {};
    try {
      const raw = window.localStorage.getItem(DOCK_STORAGE_KEY);
      return raw ? JSON.parse(raw) as DockPositions : {};
    } catch {
      return {};
    }
  }, []);

  const writeDockPosition = useCallback((viewport: DockViewport, position: DockPosition) => {
    if (typeof window === 'undefined') return;
    const nextPositions = {
      ...readDockPositions(),
      [viewport]: {
        ...position,
        viewportWidth: window.innerWidth,
        viewportHeight: window.innerHeight,
      },
    };
    try {
      window.localStorage.setItem(DOCK_STORAGE_KEY, JSON.stringify(nextPositions));
    } catch {
      /* restricted storage */
    }
  }, [readDockPositions]);

  const getDockRect = useCallback(() => {
    const rect = dockRef.current?.getBoundingClientRect();
    return {
      width: rect?.width ?? (dockViewportRef.current === 'desktop' ? 620 : 52),
      height: rect?.height ?? (dockViewportRef.current === 'desktop' ? 88 : 52),
    };
  }, []);

  /** 以底栏水平中心为锚点做视口边界裁剪，悬停放大时对称扩展不偏移 */
  const clampDockPosition = useCallback((position: DockPosition): DockPosition => {
    if (typeof window === 'undefined') return position;
    const {width, height} = getDockRect();
    const halfW = width / 2;
    const minX = DOCK_MARGIN + halfW;
    const maxX = Math.max(minX, window.innerWidth - DOCK_MARGIN - halfW);
    const maxY = Math.max(DOCK_MARGIN, window.innerHeight - height - DOCK_MARGIN);
    return {
      x: Math.min(Math.max(position.x, minX), maxX),
      y: Math.min(Math.max(position.y, DOCK_MARGIN), maxY),
    };
  }, [getDockRect]);

  const getDefaultDockPosition = useCallback((viewport: DockViewport): DockPosition => {
    if (typeof window === 'undefined') return {x: DOCK_MARGIN, y: DOCK_MARGIN};
    const {width, height} = getDockRect();
    const basePosition = viewport === 'desktop'
      ? {
          x: window.innerWidth / 2,
          y: window.innerHeight - height - DOCK_MARGIN,
        }
      : {
          x: window.innerWidth - DOCK_MARGIN - width / 2,
          y: window.innerHeight - height - DOCK_MARGIN,
        };
    return clampDockPosition(basePosition);
  }, [clampDockPosition, getDockRect]);

  const getScaledDockPosition = useCallback((position: StoredDockPosition): DockPosition => {
    if (typeof window === 'undefined' || !position.viewportWidth || !position.viewportHeight) {
      return clampDockPosition(position);
    }
    const {width, height} = getDockRect();
    const halfW = width / 2;
    const oldMinX = DOCK_MARGIN + halfW;
    const oldMaxX = Math.max(oldMinX, position.viewportWidth - DOCK_MARGIN - halfW);
    const oldMaxY = Math.max(DOCK_MARGIN, position.viewportHeight - height - DOCK_MARGIN);
    const nextMinX = DOCK_MARGIN + halfW;
    const nextMaxX = Math.max(nextMinX, window.innerWidth - DOCK_MARGIN - halfW);
    const nextMaxY = Math.max(DOCK_MARGIN, window.innerHeight - height - DOCK_MARGIN);
    const xRatio = oldMaxX === oldMinX ? 0.5 : (position.x - oldMinX) / (oldMaxX - oldMinX);
    const yRatio = oldMaxY === DOCK_MARGIN ? 0 : (position.y - DOCK_MARGIN) / (oldMaxY - DOCK_MARGIN);
    return clampDockPosition({
      x: nextMinX + xRatio * (nextMaxX - nextMinX),
      y: DOCK_MARGIN + yRatio * (nextMaxY - DOCK_MARGIN),
    });
  }, [clampDockPosition, getDockRect]);

  const resolveDockPosition = useCallback((viewport: DockViewport): DockPosition => {
    if (dockModeRef.current === 'pinned') return getDefaultDockPosition(viewport);
    const savedPosition = readDockPositions()[viewport];
    return savedPosition ? getScaledDockPosition(savedPosition) : getDefaultDockPosition(viewport);
  }, [getDefaultDockPosition, getScaledDockPosition, readDockPositions]);

  const syncDockPosition = useCallback((nextViewport?: DockViewport) => {
    if (typeof window === 'undefined') return;
    const viewport = nextViewport ?? getViewport();
    dockViewportRef.current = viewport;
    setDockViewport(viewport);
    setDockPosition(resolveDockPosition(viewport));
  }, [getViewport, resolveDockPosition]);

  const changeDockMode = useCallback((mode: DockMode) => {
    dockModeRef.current = mode;
    setDockMode(mode);
    if (typeof window !== 'undefined') {
      try {
        window.localStorage.setItem(DOCK_MODE_STORAGE_KEY, mode);
      } catch {
        /* restricted storage */
      }
    }
    syncDockPosition();
  }, [syncDockPosition]);

  useEffect(() => {
    setMounted(true);
    if (typeof window === 'undefined') return;
    let stored: DockMode = 'floating';
    try {
      stored = window.localStorage.getItem(DOCK_MODE_STORAGE_KEY) === 'pinned' ? 'pinned' : 'floating';
    } catch {
      /* restricted storage */
    }
    dockModeRef.current = stored;
    setDockMode(stored);
  }, []);

  useEffect(() => {
    if (!mounted) return;
    const frameId = window.requestAnimationFrame(() => {
      syncDockPosition();
    });
    const handleResize = () => {
      window.requestAnimationFrame(() => {
        const viewport = getViewport();
        dockViewportRef.current = viewport;
        setDockViewport(viewport);
        setDockPosition(resolveDockPosition(viewport));
      });
    };
    window.addEventListener('resize', handleResize);
    return () => {
      window.cancelAnimationFrame(frameId);
      window.removeEventListener('resize', handleResize);
    };
  }, [getViewport, mounted, resolveDockPosition, syncDockPosition]);

  const clearDockPressTimer = useCallback(() => {
    if (dockPressTimerRef.current !== null) {
      window.clearTimeout(dockPressTimerRef.current);
      dockPressTimerRef.current = null;
    }
  }, []);

  const beginDockDrag = useCallback((clientX: number, clientY: number) => {
    if (!dockPosition || typeof window === 'undefined') return;
    const viewport = getViewport();
    dockViewportRef.current = viewport;
    dragOffsetRef.current = {
      x: clientX - dockPosition.x,
      y: clientY - dockPosition.y,
    };
    isDraggingRef.current = true;
    dragMovedRef.current = false;
    const pressStart = pressStartRef.current;

    const handlePointerMove = (moveEvent: PointerEvent) => {
      const dx = moveEvent.clientX - pressStart.x;
      const dy = moveEvent.clientY - pressStart.y;
      if (!dragMovedRef.current && Math.hypot(dx, dy) < DOCK_DRAG_MOVE_EPSILON) return;
      dragMovedRef.current = true;
      const nextPosition = clampDockPosition({
        x: moveEvent.clientX - dragOffsetRef.current.x,
        y: moveEvent.clientY - dragOffsetRef.current.y,
      });
      setDockPosition(nextPosition);
    };

    const handlePointerUp = (upEvent: PointerEvent) => {
      const nextPosition = clampDockPosition({
        x: upEvent.clientX - dragOffsetRef.current.x,
        y: upEvent.clientY - dragOffsetRef.current.y,
      });
      setDockPosition(nextPosition);
      writeDockPosition(dockViewportRef.current, nextPosition);
      isDraggingRef.current = false;
      if (dragMovedRef.current) {
        suppressClickUntilRef.current = Date.now() + DOCK_CLICK_SUPPRESS_MS;
      }
      dragMovedRef.current = false;
      window.removeEventListener('pointermove', handlePointerMove);
      window.removeEventListener('pointerup', handlePointerUp);
      window.removeEventListener('pointercancel', handlePointerUp);
    };

    window.addEventListener('pointermove', handlePointerMove);
    window.addEventListener('pointerup', handlePointerUp);
    window.addEventListener('pointercancel', handlePointerUp);
  }, [clampDockPosition, dockPosition, getViewport, writeDockPosition]);

  const handleDockPointerDown = useCallback((event: React.PointerEvent<HTMLDivElement>) => {
    if (!dockPosition || event.button !== 0) return;
    if (dockMode !== 'floating') return;
    if ((event.target as HTMLElement).closest(DOCK_INTERACTIVE_SELECTOR)) return;

    pressStartRef.current = {x: event.clientX, y: event.clientY};
    clearDockPressTimer();
    pressCleanupRef.current?.();
    pressCleanupRef.current = null;

    function cleanupPressListeners() {
      window.removeEventListener('pointermove', handlePreDragMove);
      window.removeEventListener('pointerup', handlePreDragEnd);
      window.removeEventListener('pointercancel', handlePreDragEnd);
      pressCleanupRef.current = null;
    }
    function handlePreDragMove(moveEvent: PointerEvent) {
      const dx = moveEvent.clientX - pressStartRef.current.x;
      const dy = moveEvent.clientY - pressStartRef.current.y;
      if (Math.hypot(dx, dy) < DOCK_DRAG_CANCEL_DISTANCE) return;
      clearDockPressTimer();
      cleanupPressListeners();
    }
    function handlePreDragEnd() {
      clearDockPressTimer();
      cleanupPressListeners();
    }

    window.addEventListener('pointermove', handlePreDragMove);
    window.addEventListener('pointerup', handlePreDragEnd);
    window.addEventListener('pointercancel', handlePreDragEnd);
    pressCleanupRef.current = cleanupPressListeners;

    dockPressTimerRef.current = window.setTimeout(() => {
      cleanupPressListeners();
      beginDockDrag(pressStartRef.current.x, pressStartRef.current.y);
      dockPressTimerRef.current = null;
    }, DOCK_LONG_PRESS_MS);
  }, [beginDockDrag, clearDockPressTimer, dockMode, dockPosition]);

  useEffect(() => () => {
    clearDockPressTimer();
    pressCleanupRef.current?.();
  }, [clearDockPressTimer]);

  const handleDockPointerEnd = useCallback(() => {
    if (!isDraggingRef.current) {
      clearDockPressTimer();
    }
  }, [clearDockPressTimer]);

  const handleDockClickCapture = useCallback((event: React.MouseEvent<HTMLDivElement>) => {
    if (Date.now() > suppressClickUntilRef.current) return;
    event.preventDefault();
    event.stopPropagation();
  }, []);

  return {
    mounted,
    dockViewport,
    dockPosition,
    dockMode,
    dockRef,
    changeDockMode,
    handleDockPointerDown,
    handleDockPointerEnd,
    handleDockClickCapture,
  };
}
