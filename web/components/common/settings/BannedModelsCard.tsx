'use client';

import {useEffect, useState} from 'react';
import {Loader2, Save} from 'lucide-react';
import {notify} from '@/lib/toast';
import {useI18n} from '@/lib/i18n/provider';
import {qoderApi, errText} from '@/lib/api';
import {Button} from '@/components/ui/button';
import {Textarea} from '@/components/ui/textarea';

export interface BannedModelsCardProps {
  rawCfg: Record<string, unknown> | undefined;
  isInitialLoading: boolean;
  onSaved: () => Promise<unknown> | void;
}

/** 禁用模型黑名单配置卡片（独立保存，避免与网关核心策略互相覆盖） */
export function BannedModelsCard({rawCfg, isInitialLoading, onSaved}: BannedModelsCardProps) {
  const {t} = useI18n();
  const [bannedModels, setBannedModels] = useState('');
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    if (!rawCfg) return;
    const bm = rawCfg.banned_models;
    setBannedModels(Array.isArray(bm) ? bm.join('\n') : String(bm || ''));
  }, [rawCfg]);

  async function saveBannedModels() {
    setSaving(true);
    try {
      await qoderApi.saveSettings({
        banned_models: bannedModels
          .split(/[\n,;]+/)
          .map((s) => s.trim())
          .filter(Boolean),
      });
      notify.ok(t('settings.gatewaySaved'));
      await onSaved();
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setSaving(false);
    }
  }

  return (
    <section className="space-y-3 rounded-[20px] bg-muted p-5">
      <div className="flex items-center justify-between gap-2">
        <div>
          <h2 className="text-sm font-medium">{t('settings.bannedModelsTitle')}</h2>
          <p className="text-xs text-muted-foreground">{t('settings.bannedModelsDesc')}</p>
        </div>
        <Button size="sm" className="rounded-full" disabled={saving || isInitialLoading} onClick={() => void saveBannedModels()}>
          {saving ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Save className="h-3.5 w-3.5" />}
          {t('settings.bannedModelsSave')}
        </Button>
      </div>
      <Textarea
        value={bannedModels}
        onChange={(e) => setBannedModels(e.target.value)}
        rows={4}
        placeholder={t('settings.bannedModelsPlaceholder')}
        className="bg-background font-mono text-xs"
      />
    </section>
  );
}
