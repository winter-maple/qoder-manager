'use client';

import dynamic from 'next/dynamic';
import {useEffect, useState} from 'react';
import {
  BarChart3,
  Boxes,
  KeyRound,
  PlusCircle,
  ScrollText,
  Settings,
  TrendingUp,
  User,
  Users,
} from 'lucide-react';
import {FloatingDock} from '@/components/ui/floating-dock';
import {useAuth} from '@/lib/auth-context';
import {useT} from '@/lib/i18n/provider';
import {DockTipBubble} from '@/components/common/layout/DockTipBubble';
import {useDockPosition} from '@/components/common/layout/useDockPosition';

const AddAccountDialog = dynamic(
  () => import('@/components/common/accounts/AddAccountDialog').then((m) => m.AddAccountDialog),
  {ssr: false},
);
const ProfileDialog = dynamic(
  () => import('@/components/common/layout/ProfileDialog').then((m) => m.ProfileDialog),
  {ssr: false},
);

const IconOptions = {
  className: 'h-4 w-4',
} as const;

type ActiveDockModal = 'profile' | 'add' | null;

export function ManagementBar() {
  const {isAdmin} = useAuth();
  const t = useT();
  const [activeModal, setActiveModal] = useState<ActiveDockModal>(null);

  const {
    mounted,
    dockViewport,
    dockPosition,
    dockMode,
    dockRef,
    changeDockMode,
    handleDockPointerDown,
    handleDockPointerEnd,
    handleDockClickCapture,
  } = useDockPosition();

  useEffect(() => {
    const openAdd = () => setActiveModal('add');
    window.addEventListener('workbuddy-manager:open-add-account', openAdd);
    return () => {
      window.removeEventListener('workbuddy-manager:open-add-account', openAdd);
    };
  }, []);

  const dockItems = [
    {
      title: t('nav.dashboard'),
      icon: <BarChart3 {...IconOptions} />,
      href: '/dashboard',
      groupKey: 'overview',
      groupLabel: t('nav.groupOverview'),
    },
    {
      title: t('nav.accounts'),
      icon: <Users {...IconOptions} />,
      href: '/accounts',
      groupKey: 'ops',
      groupLabel: t('nav.groupOps'),
    },
    {
      title: t('nav.keys'),
      icon: <KeyRound {...IconOptions} />,
      href: '/keys',
      groupKey: 'ops',
    },
    {
      title: t('nav.models'),
      icon: <Boxes {...IconOptions} />,
      href: '/models',
      groupKey: 'ops',
    },
    {
      title: t('nav.stats'),
      icon: <TrendingUp {...IconOptions} />,
      href: '/stats',
      groupKey: 'governance',
      groupLabel: t('nav.groupGovernance'),
    },
    {
      title: t('nav.logs'),
      icon: <ScrollText {...IconOptions} />,
      href: '/logs',
      groupKey: 'governance',
    },
    {
      title: t('nav.settings'),
      icon: <Settings {...IconOptions} />,
      href: '/settings',
      groupKey: 'governance',
    },
    {
      title: t('nav.quickAdd'),
      icon: <PlusCircle {...IconOptions} />,
      groupKey: 'actions',
      customComponent: (
        <div
          data-slot="dock-quick-add"
          data-dock-no-drag="true"
          onClick={() => {
            if (isAdmin) setActiveModal('add');
          }}
          className="w-full h-full flex items-center justify-center cursor-pointer rounded transition-colors"
        >
          <PlusCircle className="h-4 w-4" />
        </div>
      ),
    },
    {
      title: t('nav.profile'),
      icon: <User {...IconOptions} />,
      groupKey: 'actions',
      customComponent: (
        <div
          data-slot="dock-profile-trigger"
          data-dock-no-drag="true"
          onClick={() => setActiveModal('profile')}
          className="w-full h-full flex items-center justify-center cursor-pointer rounded transition-colors"
        >
          <User className="h-4 w-4" />
        </div>
      ),
    },
  ];

  return (
    <>
      <div
        ref={dockRef}
        data-slot="dock-root"
        className="fixed z-40 select-none touch-none"
        onPointerDown={handleDockPointerDown}
        onPointerUp={handleDockPointerEnd}
        onPointerCancel={handleDockPointerEnd}
        onClickCapture={handleDockClickCapture}
        style={
          activeModal !== null
            ? {visibility: 'hidden'}
            : dockPosition
              ? {left: dockPosition.x, top: dockPosition.y, transform: 'translateX(-50%)'}
              : {visibility: 'hidden'}
        }
      >
        <DockTipBubble mounted={mounted} dockViewport={dockViewport} dockMode={dockMode} />
        <FloatingDock
          items={dockItems}
          desktopClassName="bg-background/70 backdrop-blur-md border border-border/40 shadow-lg shadow-black/10 dark:shadow-white/5 h-16 pb-3 px-4 gap-2"
          mobileButtonClassName="bg-background/70 backdrop-blur-md border border-border/40 shadow-lg shadow-black/10 dark:shadow-white/5 h-12 w-12"
        />
      </div>

      {activeModal === 'profile' && (
        <ProfileDialog
          open
          onOpenChange={(open) => { if (!open) setActiveModal(null); }}
          mounted={mounted}
          dockMode={dockMode}
          onToggleDockMode={() => changeDockMode(dockMode === 'floating' ? 'pinned' : 'floating')}
        />
      )}

      {activeModal === 'add' && (
        <AddAccountDialog
          open
          onOpenChange={(open) => { if (!open) setActiveModal(null); }}
          onSuccess={() => {
            /* 账号页会在打开时自行刷新 */
          }}
        />
      )}
    </>
  );
}
