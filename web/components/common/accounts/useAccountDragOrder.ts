'use client';

import {useCallback, useEffect, useRef, useState} from 'react';
import type React from 'react';
import {accountApi, errText} from '@/lib/api';
import {notify} from '@/lib/toast';
import {useI18n} from '@/lib/i18n/provider';
import type {Account} from '@/lib/types';

/**
 * 把 `dragged` 挪到 `target` 的前面或后面，返回新数组。
 *
 * 用 `filter` 先摘掉被拖的那个，再按目标位置插回去 —— 不能靠 `indexOf` 摘除：
 * 被拖的账号可能还不在顺序里（刚加的号、从没排过序的分组），`indexOf` 返回 -1
 * 而 `splice(-1, 1)` 会删掉最后一项，用户会看到"拖一下少了一个号"。
 */
export function moveWithin(
  order: readonly string[],
  dragged: string,
  target: string,
  after: boolean,
): string[] {
  const rest = order.filter((uid) => uid !== dragged);
  const at = rest.indexOf(target);
  if (at < 0) return [...order];
  rest.splice(after ? at + 1 : at, 0, dragged);
  return rest;
}

/**
 * 账号列表服务端自定义顺序与长按拖拽排序 hook：
 *  · 长按「头像 / 昵称」320ms 进入拖动（移动超过 8px 视为选字/滚动并取消）；
 *  · 拖动时实时按 `tr[data-uid]` 位置调整顺序，按 Escape 恢复拖前顺序；
 *  · 松手落库到服务端（server/services/accountorder.py），多终端共享展示顺序。
 */
export function useAccountDragOrder({
  groupId,
  isAdmin,
  visible,
  onEnterManualSort,
}: {
  groupId: number | null;
  isAdmin: boolean;
  visible: Account[];
  /** 进入拖动时临时切到自定义排序视图（不写本地偏好） */
  onEnterManualSort: () => void;
}) {
  const {t} = useI18n();
  const [manualOrder, setManualOrder] = useState<string[]>([]);
  const [draggingUid, setDraggingUid] = useState<string | null>(null);

  const dragPressRef = useRef<{uid: string; x: number; y: number; timer: number | null} | null>(null);
  const draggingRef = useRef<string | null>(null);
  const manualOrderRef = useRef<string[]>([]);
  const visibleRef = useRef<Account[]>([]);
  const dragStartOrderRef = useRef<string[]>([]);
  const onEnterManualSortRef = useRef(onEnterManualSort);

  useEffect(() => { draggingRef.current = draggingUid; }, [draggingUid]);
  useEffect(() => { manualOrderRef.current = manualOrder; }, [manualOrder]);
  useEffect(() => { visibleRef.current = visible; }, [visible]);
  useEffect(() => { onEnterManualSortRef.current = onEnterManualSort; }, [onEnterManualSort]);

  useEffect(() => {
    let alive = true;
    accountApi.order(groupId)
      .then((res) => { if (alive) setManualOrder(res.order ?? []); })
      // 取不到顺序不该让整页报错：退化成空顺序 = 后端顺序，用户仍能正常操作。
      .catch(() => { if (alive) setManualOrder([]); });
    return () => { alive = false; };
  }, [groupId]);

  const persistOrder = useCallback(async (order: string[]) => {
    try {
      const res = await accountApi.saveOrder(order, groupId);
      setManualOrder(res.order ?? order);
      notify.ok(t('accounts.orderSaved'));
    } catch (exc) {
      notify.err(t('accounts.orderSaveFailed'), errText(exc));
    }
  }, [groupId, t]);

  useEffect(() => {
    function clearPress() {
      const press = dragPressRef.current;
      if (press?.timer) clearTimeout(press.timer);
      dragPressRef.current = null;
    }

    function onMove(e: PointerEvent) {
      const press = dragPressRef.current;
      if (press) {
        if (Math.abs(e.clientX - press.x) > 8 || Math.abs(e.clientY - press.y) > 8) clearPress();
        return;
      }
      const dragged = draggingRef.current;
      if (!dragged) return;
      e.preventDefault();

      const el = document.elementFromPoint(e.clientX, e.clientY) as HTMLElement | null;
      const target = el?.closest?.('tr[data-uid]') as HTMLElement | null;
      const overUid = target?.dataset.uid;
      if (!target || !overUid || overUid === dragged) return;

      const rect = target.getBoundingClientRect();
      const after = e.clientY > rect.top + rect.height / 2;
      setManualOrder((prev) => moveWithin(
        // 第一次拖动时顺序还是空的：以当前可见顺序为底稿，否则没有可插入的位置
        prev.length ? prev : visibleRef.current.map((a) => a.uid), dragged, overUid, after,
      ));
    }

    function onUp() {
      clearPress();
      if (!draggingRef.current) return;
      setDraggingUid(null);
      void persistOrder(manualOrderRef.current);
    }

    function onKey(e: KeyboardEvent) {
      if (e.key !== 'Escape' || !draggingRef.current) return;
      setManualOrder(dragStartOrderRef.current);
      setDraggingUid(null);
      dragPressRef.current = null;
    }

    document.addEventListener('pointermove', onMove, true);
    document.addEventListener('pointerup', onUp, true);
    document.addEventListener('pointercancel', onUp, true);
    document.addEventListener('keydown', onKey);
    return () => {
      clearPress();
      document.removeEventListener('pointermove', onMove, true);
      document.removeEventListener('pointerup', onUp, true);
      document.removeEventListener('pointercancel', onUp, true);
      document.removeEventListener('keydown', onKey);
    };
  }, [persistOrder]);

  const handleDragPointerDown = useCallback((e: React.PointerEvent, a: Account) => {
    // 顺序是**所有人**看到的，所以只有管理员能改（后端同样设了管理员门槛）
    if (!isAdmin || e.button !== 0) return;
    dragPressRef.current = {
      uid: a.uid,
      x: e.clientX,
      y: e.clientY,
      timer: window.setTimeout(() => {
        dragPressRef.current = null;
        dragStartOrderRef.current = manualOrderRef.current;
        // 别的排序档位下松手会被立刻覆盖回去，所以拖动前先切到自定义顺序。
        // 这是系统替用户做的临时切换，不写本地偏好——拖一下不该改掉用户
        // 自己选的默认视图（见 display-prefs.ts 的说明，测试有断言钉住）。
        onEnterManualSortRef.current();
        setDraggingUid(a.uid);
      }, 320),
    };
  }, [isAdmin]);

  return {
    manualOrder,
    draggingUid,
    handleDragPointerDown,
  };
}
