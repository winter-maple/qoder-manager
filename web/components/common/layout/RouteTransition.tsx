'use client';

import {useEffect, type ReactNode} from 'react';
import {usePathname, useRouter} from 'next/navigation';
import {BASE_PATH} from '@/lib/base-path';

const PREFETCH_ROUTES = [
  '/dashboard',
  '/accounts',
  '/keys',
  '/models',
  '/stats',
  '/logs',
  '/settings',
] as const;

/**
 * Derive a stable top-level stage key so switching sub-tabs inside `/settings/*`
 * keeps `SettingsLayout` rock-solid while switching top-level pages triggers
 * a crisp compositor-only entrance animation (`wb-page-stage`).
 */
function routeStageKey(pathname: string): string {
  const stripped =
    BASE_PATH && pathname.startsWith(BASE_PATH)
      ? pathname.slice(BASE_PATH.length) || '/'
      : pathname;
  const clean = stripped.replace(/\/+$/, '') || '/';
  if (clean === '/settings' || clean.startsWith('/settings/')) return '/settings';
  return clean;
}

export function RouteTransition({children}: {children: ReactNode}) {
  const pathname = usePathname() || '/';
  const router = useRouter();
  const stageKey = routeStageKey(pathname);

  // Warm the static-export RSC payloads & JS chunks for top-level routes when idle
  useEffect(() => {
    const prefetchAll = () => {
      for (const route of PREFETCH_ROUTES) {
        try {
          router.prefetch(route);
        } catch {
          /* ignore prefetch failures on offline/restricted hosts */
        }
      }
    };
    if (typeof window !== 'undefined' && 'requestIdleCallback' in window) {
      const id = window.requestIdleCallback(prefetchAll, {timeout: 1500});
      return () => window.cancelIdleCallback(id);
    }
    const timer = setTimeout(prefetchAll, 300);
    return () => clearTimeout(timer);
  }, [router]);

  return (
    <div key={stageKey} className="wb-page-stage flex min-h-0 flex-1 flex-col">
      {children}
    </div>
  );
}
