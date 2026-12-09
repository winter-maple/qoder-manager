'use client';

import dynamic from 'next/dynamic';
import {memo, useEffect} from 'react';
import {useRouter} from 'next/navigation';
import {MotionConfig} from 'motion/react';
import {ManagementBar} from '@/components/common/layout/ManagementBar';
import {CommandPalette} from '@/components/common/layout/CommandPalette';
import {LanguageToggle} from '@/components/common/layout/LanguageToggle';
import {RealmToggle} from '@/components/common/layout/RealmToggle';
import {RouteTransition} from '@/components/common/layout/RouteTransition';
import {RealmProvider} from '@/lib/realm-context';
import {useAuth} from '@/lib/auth-context';

const WhatsNewDialog = dynamic(
  () => import('@/components/common/layout/WhatsNewDialog').then((m) => m.WhatsNewDialog),
  {ssr: false},
);

const MemoizedManagementBar = memo(ManagementBar);

export default function MainLayout({
  children,
}: {
  children: React.ReactNode
}) {
  const {me, loading} = useAuth();
  const router = useRouter();

  // 仅在确认未登录时跳转
  useEffect(() => {
    if (!loading && !me) router.replace('/login');
  }, [loading, me, router]);

  // 未完成鉴权或未登录时不提前挂载业务页面，避免首屏并发触发 401 请求风暴
  if (loading || !me) {
    return <div className="min-h-screen" />;
  }

  return (
    <MotionConfig reducedMotion="user">
      <RealmProvider>
        <div className="min-h-screen flex flex-col">
          <MemoizedManagementBar />
          <div className="flex flex-1 flex-col">
            <div className="@container/main flex flex-1 flex-col gap-2">
              <div className="flex min-h-0 flex-1 flex-col px-4 pt-12 py-8 sm:px-6 md:px-8 lg:px-12">
                <div className="mx-auto flex min-h-0 w-full max-w-7xl flex-1 flex-col gap-4 pb-24 md:gap-6">
                  {/*
                    版本切换固定在右上角：底栏是照 LDC 原样保留的，控件不往那里加。
                    移动端只显示图标（compact），避免窄屏被它占掉一行。

                    命令面板（⌘K）挂在同一行，且放在最左：它是**入口**，语言与版本是
                    **状态**，入口排在状态前面才符合扫读顺序。放在布局里而不是某一页里，
                    是因为它必须在每一页都能按得出来（快捷键监听也挂在它自己身上）。
                  */}
                  <div className="flex flex-wrap items-center justify-end gap-2">
                    <CommandPalette />
                    <LanguageToggle />
                    <RealmToggle />
                  </div>
                  <RouteTransition>{children}</RouteTransition>
                </div>
              </div>
            </div>
          </div>
        </div>
        {/* 升级后的「本次更新」公告：每个版本只弹一次（按 localStorage 记录的版本号）。 */}
        <WhatsNewDialog />
      </RealmProvider>
    </MotionConfig>
  );
}
