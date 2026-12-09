'use client';

import {HelpCircle} from 'lucide-react';
import {Popover, PopoverContent, PopoverTrigger} from '@/components/ui/popover';
import {cn} from '@/lib/utils';

export interface MetricToggletipProps {
  label: string;
  content: string;
  className?: string;
}

/**
 * Accessible toggletip (`?` button) that reveals explanatory text on click,
 * Enter/Space, and closes on Escape or outside interaction.
 */
export function MetricToggletip({label, content, className}: MetricToggletipProps) {
  return (
    <Popover>
      <PopoverTrigger asChild>
        <button
          type="button"
          aria-label={label}
          className={cn(
            'inline-flex h-4 w-4 shrink-0 items-center justify-center rounded-full text-muted-foreground/75 transition-colors hover:text-foreground focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring',
            className,
          )}
        >
          <HelpCircle className="h-3.5 w-3.5" aria-hidden="true" />
        </button>
      </PopoverTrigger>
      <PopoverContent
        side="top"
        align="center"
        className="w-64 rounded-xl border-border/80 px-3 py-2.5 text-xs leading-relaxed text-popover-foreground shadow-lg"
      >
        {content}
      </PopoverContent>
    </Popover>
  );
}
