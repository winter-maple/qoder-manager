'use client';

import {useState} from 'react';
import {Loader2, Stethoscope} from 'lucide-react';
import {notify} from '@/lib/toast';
import {useI18n} from '@/lib/i18n/provider';
import {qoderApi, errText} from '@/lib/api';
import {Button} from '@/components/ui/button';
import {Input} from '@/components/ui/input';

/** 上游排队 / 连通性即时诊断卡片 */
export function QueueDiagCard({defaultRealm}: {defaultRealm: string}) {
  const {t} = useI18n();
  const [diagModel, setDiagModel] = useState('auto');
  const [diagBusy, setDiagBusy] = useState(false);
  const [diagRes, setDiagRes] = useState<Record<string, unknown> | null>(null);

  async function runQueueDiag() {
    setDiagBusy(true);
    setDiagRes(null);
    try {
      const r = await qoderApi.diagQueue({
        model: diagModel.trim() || 'auto',
        realm: defaultRealm === 'intl' ? 'global' : 'cn',
      });
      setDiagRes(r);
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setDiagBusy(false);
    }
  }

  return (
    <section className="space-y-3 rounded-[20px] bg-muted p-5">
      <div className="flex items-center gap-2 text-sm font-medium">
        <Stethoscope className="h-4 w-4" />
        {t('settings.queueDiagTitle')}
      </div>
      <p className="text-xs text-muted-foreground">
        {t('settings.queueDiagDesc')}
      </p>
      <div className="flex flex-wrap items-center gap-2">
        <Input
          value={diagModel}
          onChange={(e) => setDiagModel(e.target.value)}
          placeholder={t('settings.queueDiagModelPlaceholder')}
          className="h-8 max-w-xs bg-background font-mono text-xs"
        />
        <Button size="sm" variant="outline" className="rounded-full" disabled={diagBusy} onClick={() => void runQueueDiag()}>
          {diagBusy ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Stethoscope className="h-3.5 w-3.5" />}
          {t('settings.queueDiagRun')}
        </Button>
      </div>
      {diagRes && (
        <pre className="scroll-slim max-h-60 overflow-auto rounded-xl bg-background p-3 font-mono text-[11px]">
          {JSON.stringify(diagRes, null, 2)}
        </pre>
      )}
    </section>
  );
}
