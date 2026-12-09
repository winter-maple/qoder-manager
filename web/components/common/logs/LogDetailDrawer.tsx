'use client';

import type {RequestLog} from '@/lib/types';
import {fmtCredit, fmtDateTime, fmtLatency, fmtMoney, fmtNumber} from '@/lib/format';
import {useT} from '@/lib/i18n/provider';
import {AgentTraceDrawerSection} from '@/components/common/logs/AgentTracePanel';
import {CopyButton} from '@/components/ui/copy-button';
import {
  Drawer,
  DrawerContent,
  DrawerDescription,
  DrawerHeader,
  DrawerTitle,
} from '@/components/ui/drawer';

export interface LogDetailDrawerProps {
  detail: RequestLog | null;
  onClose: () => void;
}

/** 单条请求日志详情抽屉（含 Agent 追踪区块与可复制字段） */
export function LogDetailDrawer({detail, onClose}: LogDetailDrawerProps) {
  const t = useT();

  return (
    <Drawer open={!!detail} onOpenChange={(v) => !v && onClose()}>
      <DrawerContent>
        <DrawerHeader>
          <DrawerTitle>{t('logs.detailTitle', {id: detail?.id ?? ''})}</DrawerTitle>
          <DrawerDescription>{detail ? fmtDateTime(detail.ts) : ''}</DrawerDescription>
        </DrawerHeader>
        {detail && (
          <div className="min-h-0 flex-1 space-y-3 overflow-y-auto px-4 pb-8 text-xs">
            <AgentTraceDrawerSection log={detail} />
            {([
              ['ip', t('logs.rowIp'), detail.ip],
              ['key', t('logs.rowKey'), detail.key_name || '—'],
              ['account', t('logs.rowAccount'), detail.account || t('logs.accountPending')],
              ['model', t('logs.rowModel'), detail.model || '—'],
              ['mapped', t('logs.rowMappedModel'), detail.mapped_model || '—'],
              ['status', t('logs.rowStatus'), String(detail.status)],
              [
                'firstFrame',
                t('logs.rowFirstFrame'),
                detail.first_frame_ms != null
                  ? fmtLatency(detail.first_frame_ms)
                  : t('logs.notCollected'),
              ],
              [
                'firstToken',
                t('logs.rowFirstToken'),
                detail.first_token_ms != null
                  ? fmtLatency(detail.first_token_ms)
                  : t('logs.notCollected'),
              ],
              ['latency', t('logs.rowLatency'), fmtLatency(detail.latency_ms)],
              [
                'tps',
                t('logs.rowTps'),
                typeof detail.tokens_per_sec === 'number' && detail.tokens_per_sec > 0
                  ? `${detail.tokens_per_sec.toFixed(1)} tok/s`
                  : '—',
              ],
              [
                'cost',
                t('logs.rowCost'),
                detail.cost != null ? fmtMoney(detail.cost) : t('logs.costUnavailable'),
              ],
              ['promptTokens', 'Prompt Token', fmtNumber(detail.prompt_tokens)],
              ['completionTokens', 'Completion Token', fmtNumber(detail.completion_tokens)],
              [
                'cacheHit',
                t('logs.rowCacheHit'),
                detail.cache_hit_tokens != null
                  ? fmtNumber(detail.cache_hit_tokens)
                  : t('logs.notCollected'),
              ],
              [
                'cacheMiss',
                t('logs.rowCacheMiss'),
                detail.cache_miss_tokens != null
                  ? fmtNumber(detail.cache_miss_tokens)
                  : t('logs.notCollected'),
              ],
              [
                'cacheWrite',
                t('logs.rowCacheWrite'),
                detail.cache_write_tokens != null
                  ? fmtNumber(detail.cache_write_tokens)
                  : t('logs.notCollected'),
              ],
              [
                'credit',
                t('logs.rowCredit'),
                typeof detail.credit === 'number'
                  ? fmtCredit(detail.credit) + (detail.credit > 0 ? '' : t('logs.unbilled'))
                  : t('logs.noCredit'),
              ],
              ['stream', t('logs.rowStream'), detail.stream ? t('common.yes') : t('common.no')],
              ['ua', 'User-Agent', detail.ua || '—'],
              ['error', t('logs.rowError'), detail.error || '—'],
            ] as [string, string, string][]).map(([id, k, v]) => {
              const copyable = ['ip', 'ua', 'error'].includes(id) && v !== '—';
              return (
                <div key={id} className="flex items-start gap-3">
                  <div className="w-32 shrink-0 text-muted-foreground">{k}</div>
                  <div className="min-w-0 flex-1 break-all font-mono">{v}</div>
                  {copyable && <CopyButton value={v} title={t('logs.copyField', {field: k})} className="-mt-1" />}
                </div>
              );
            })}
          </div>
        )}
      </DrawerContent>
    </Drawer>
  );
}
