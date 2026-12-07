'use client';

import {useMemo, useState} from 'react';
import {
  CheckCircle2,
  ExternalLink,
  FileCode2,
  Loader2,
  RefreshCw,
  RotateCcw,
  Search,
  Sparkles,
  Terminal,
  Wand2,
} from 'lucide-react';
import {useAsyncAll} from '@/lib/use-async-data';
import {BASE_PATH} from '@/lib/base-path';
import {useRealm} from '@/lib/realm-context';
import {useI18n} from '@/lib/i18n/provider';
import {keyApi, qoderApi, errText} from '@/lib/api';
import {notify} from '@/lib/toast';
import {PageHeader} from '@/components/common/layout/PageHeader';
import {StatCard} from '@/components/common/layout/StatCard';
import {LoadError} from '@/components/common/states/LoadError';
import {SkeletonBar} from '@/components/common/states/SkeletonBar';
import {Button} from '@/components/ui/button';
import {Badge} from '@/components/ui/badge';
import {Input} from '@/components/ui/input';
import {Label} from '@/components/ui/label';
import {CopyButton} from '@/components/ui/copy-button';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from '@/components/animate-ui/radix/dialog';

interface ClientRow {
  id: string;
  label: string;
  desc?: string;
  protocol?: string;
  installed?: boolean;
  mode?: 'automatic' | 'manual' | string;
  category?: string;
  docs_url?: string;
  guide?: string;
  config_paths?: string[];
  configured?: boolean;
  applied_at?: string | null;
  base_url?: string | null;
  model?: string | null;
}

export default function AgentsPage() {
  const {realm} = useRealm();
  const {t, tp} = useI18n();
  const [search, setSearch] = useState('');
  const [filterMode, setFilterMode] = useState<'all' | 'automatic' | 'installed' | 'configured'>('all');
  const [baseUrl, setBaseUrl] = useState(() =>
    typeof window !== 'undefined' ? `${window.location.origin}${BASE_PATH}` : 'http://127.0.0.1:8790',
  );
  const [selectedKeyId, setSelectedKeyId] = useState('__none__');
  const [customKey, setCustomKey] = useState('');
  const [selectedModel, setSelectedModel] = useState('auto');
  const [busyId, setBusyId] = useState<string | null>(null);
  const [tplDialog, setTplDialog] = useState<{label: string; content: string} | null>(null);

  const {values, errors, isInitialLoading, isInitialFailed, isRefreshing, reload} = useAsyncAll({
    overview: () => qoderApi.agentsOverview(),
    models: () => qoderApi.agentsModels(realm),
    keys: () => keyApi.list(),
  }, [realm]);

  const clients = useMemo(
    () => ((values.overview?.clients ?? []) as unknown as ClientRow[]),
    [values.overview],
  );
  const loopback = Boolean(values.overview?.loopback ?? true);
  const modelList = values.models?.models ?? [];
  const keys = values.keys ?? [];

  const installedCount = clients.filter((c) => c.installed).length;
  const autoCount = clients.filter((c) => c.mode === 'automatic').length;
  const configuredCount = clients.filter((c) => c.configured).length;

  const filtered = useMemo(() => {
    const kw = search.trim().toLowerCase();
    return clients.filter((c) => {
      if (filterMode === 'automatic' && c.mode !== 'automatic') return false;
      if (filterMode === 'installed' && !c.installed) return false;
      if (filterMode === 'configured' && !c.configured) return false;
      if (!kw) return true;
      return (
        c.id.toLowerCase().includes(kw) ||
        (c.label || '').toLowerCase().includes(kw) ||
        (c.category || '').toLowerCase().includes(kw) ||
        (c.category ? tp(c.category).toLowerCase().includes(kw) : false) ||
        (c.desc || '').toLowerCase().includes(kw) ||
        (c.desc ? tp(c.desc).toLowerCase().includes(kw) : false)
      );
    });
  }, [clients, filterMode, search, tp]);

  async function resolveApiKey(): Promise<string> {
    if (customKey.trim()) return customKey.trim();
    if (selectedKeyId !== '__none__') {
      const numeric = Number(selectedKeyId);
      if (Number.isFinite(numeric)) {
        const res = await keyApi.reveal(numeric);
        return res.key;
      }
    }
    return '';
  }

  async function handleApply(client: ClientRow) {
    setBusyId(client.id);
    try {
      const apiKey = await resolveApiKey();
      await qoderApi.applyAgent({
        client: client.id,
        base_url: baseUrl.trim() || 'http://127.0.0.1:8790',
        api_key: apiKey,
        model: selectedModel === 'auto' ? undefined : selectedModel,
        fetch_models: true,
      });
      notify.ok(t('agents.applyOk', {label: client.label}), t('agents.applyOkHint'));
      await reload();
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setBusyId(null);
    }
  }

  async function handleRestore(client: ClientRow) {
    setBusyId(client.id);
    try {
      await qoderApi.restoreAgent(client.id);
      notify.ok(t('agents.restoreOk', {label: client.label}));
      await reload();
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setBusyId(null);
    }
  }

  async function handleViewTemplate(client: ClientRow) {
    setBusyId(client.id);
    try {
      const res = await qoderApi.agentTemplate(client.id, baseUrl.trim() || 'http://127.0.0.1:8790', selectedModel);
      const files = Array.isArray(res.files)
        ? (res.files as {role?: string; path?: string; content?: string}[])
        : [];
      let text = '';
      if (files.length > 0) {
        text = files
          .map((f) => {
            const header = f.role || f.path ? `# ${f.role || f.path}\n` : '';
            return `${header}${f.content || ''}`.trimEnd();
          })
          .filter(Boolean)
          .join('\n\n');
      }
      if (!text && typeof res.guide === 'string' && res.guide.trim()) {
        text = tp(res.guide.trim());
      } else if (text && typeof res.guide === 'string' && res.guide.trim()) {
        text = `${t('agents.guideCommentPrefix', {guide: tp(res.guide.trim())})}\n\n${text}`;
      }
      if (!text) {
        text = typeof res.snippet === 'string'
          ? res.snippet
          : typeof res.template === 'string'
            ? res.template
            : JSON.stringify(res, null, 2);
      }
      setTplDialog({label: client.label, content: text});
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setBusyId(null);
    }
  }

  const header = (
    <PageHeader
      title={t('agents.title')}
      description={t('agents.description')}
      actions={
        <Button variant="outline" size="sm" className="rounded-full" onClick={() => void reload()}>
          <RefreshCw className={`h-3.5 w-3.5 ${isRefreshing ? 'animate-spin' : ''}`} />
          {t('agents.rescan')}
        </Button>
      }
    />
  );

  if (isInitialFailed || isInitialLoading) {
    return (
      <div className="flex flex-col gap-4 md:gap-6">
        {header}
        {isInitialFailed ? (
          <LoadError variant="page" onRetry={reload} />
        ) : (
          <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
            {Array.from({length: 4}, (_, i) => (
              <div key={i} className="h-24 rounded-[20px] bg-muted p-4">
                <SkeletonBar className="h-3 w-20" />
                <SkeletonBar className="mt-3 h-6 w-16" />
              </div>
            ))}
          </div>
        )}
      </div>
    );
  }

  return (
    <div className="flex flex-col gap-4 md:gap-6" aria-busy={isRefreshing}>
      {header}
      {Object.keys(errors).length > 0 && <LoadError message={t('state.partialFailed')} onRetry={reload} />}

      <section className="grid grid-cols-2 gap-3 lg:grid-cols-4 md:gap-4">
        <StatCard label={t('agents.statCovered')} value={String(clients.length)} hint={t('agents.statCoveredHint')} icon={Terminal} tone="info" />
        <StatCard label={t('agents.statAuto')} value={String(autoCount)} hint={t('agents.statAutoHint')} icon={Wand2} tone="accent" />
        <StatCard label={t('agents.statInstalled')} value={String(installedCount)} hint={loopback ? t('agents.statInstalledLocalHint') : t('agents.statInstalledRemoteHint')} icon={Sparkles} tone="warning" />
        <StatCard label={t('agents.statConfigured')} value={String(configuredCount)} hint={t('agents.statConfiguredHint')} icon={CheckCircle2} tone="success" />
      </section>

      <section className="rounded-[20px] bg-muted p-4">
        <div className="grid grid-cols-1 gap-3 md:grid-cols-4">
          <div className="space-y-1.5">
            <Label className="text-[11px] text-muted-foreground">{t('agents.baseUrl')}</Label>
            <Input value={baseUrl} onChange={(e) => setBaseUrl(e.target.value)} className="bg-background font-mono text-xs" />
          </div>
          <div className="space-y-1.5">
            <Label className="text-[11px] text-muted-foreground">{t('agents.existingKey')}</Label>
            <Select value={selectedKeyId} onValueChange={setSelectedKeyId}>
              <SelectTrigger className="bg-background"><SelectValue /></SelectTrigger>
              <SelectContent>
                <SelectItem value="__none__">{t('agents.existingKeyNone')}</SelectItem>
                {keys.map((k) => (
                  <SelectItem key={k.id} value={String(k.id)}>{k.name} ({k.prefix})</SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>
          <div className="space-y-1.5">
            <Label className="text-[11px] text-muted-foreground">{t('agents.manualKey')}</Label>
            <Input
              value={customKey}
              onChange={(e) => setCustomKey(e.target.value)}
              placeholder={t('agents.manualKeyPlaceholder')}
              className="bg-background font-mono text-xs"
            />
          </div>
          <div className="space-y-1.5">
            <Label className="text-[11px] text-muted-foreground">{t('agents.defaultModel')}</Label>
            <Select value={selectedModel} onValueChange={setSelectedModel}>
              <SelectTrigger className="bg-background"><SelectValue /></SelectTrigger>
              <SelectContent>
                <SelectItem value="auto">{t('agents.autoModel')}</SelectItem>
                {modelList.map((m) => (
                  <SelectItem key={m} value={m}>{m}</SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>
        </div>
      </section>

      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="relative w-full max-w-xs">
          <Search className="pointer-events-none absolute left-3 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-muted-foreground" />
          <Input
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            placeholder={t('agents.searchPlaceholder')}
            className="h-8 rounded-full bg-muted pl-8 text-xs"
          />
        </div>
        <div className="flex flex-wrap items-center gap-1.5">
          {([
            ['all', t('agents.filterAll', {n: clients.length})],
            ['automatic', t('agents.filterAuto', {n: autoCount})],
            ['installed', t('agents.filterInstalled', {n: installedCount})],
            ['configured', t('agents.filterConfigured', {n: configuredCount})],
          ] as const).map(([val, label]) => (
            <Button
              key={val}
              size="sm"
              variant={filterMode === val ? 'default' : 'outline'}
              className="h-7 rounded-full text-xs"
              onClick={() => setFilterMode(val)}
            >
              {label}
            </Button>
          ))}
        </div>
      </div>

      <section className="grid grid-cols-1 gap-3 md:grid-cols-2 lg:grid-cols-3">
        {filtered.map((c) => (
          <div key={c.id} className="flex flex-col justify-between gap-3 rounded-[20px] bg-muted p-4">
            <div className="space-y-2">
              <div className="flex items-start justify-between gap-2">
                <div className="min-w-0">
                  <div className="flex items-center gap-1.5">
                    <span className="truncate text-sm font-medium">{c.label}</span>
                    {c.configured && (
                      <Badge variant="secondary" className="h-4 rounded-full bg-emerald-500/15 px-1.5 text-[10px] text-emerald-500">
                        {t('agents.badgeConfigured')}
                      </Badge>
                    )}
                  </div>
                  <div className="mt-0.5 flex flex-wrap items-center gap-1.5 text-[10px] text-muted-foreground">
                    {c.category && <span>{tp(c.category)}</span>}
                    {c.protocol && <Badge variant="outline" className="h-4 rounded-full px-1.5 font-mono text-[10px]">{c.protocol}</Badge>}
                    {c.installed && <Badge variant="secondary" className="h-4 rounded-full px-1.5 text-[10px]">{t('agents.badgeInstalled')}</Badge>}
                  </div>
                </div>
                {c.docs_url && (
                  <a
                    href={c.docs_url}
                    target="_blank"
                    rel="noopener noreferrer"
                    className="text-muted-foreground hover:text-foreground"
                    title={t('agents.officialDocs')}
                  >
                    <ExternalLink className="h-3.5 w-3.5" />
                  </a>
                )}
              </div>
              <p className="text-xs leading-5 text-muted-foreground">{tp(c.desc || c.guide || '')}</p>
              {c.config_paths && c.config_paths.length > 0 && (
                <div className="truncate font-mono text-[10px] text-muted-foreground/80" title={c.config_paths[0]}>
                  {c.config_paths[0]}
                </div>
              )}
            </div>

            <div className="flex flex-wrap items-center gap-1.5 pt-1">
              {c.mode === 'automatic' && loopback && (
                <Button
                  size="sm"
                  className="h-7 rounded-full text-xs"
                  disabled={busyId !== null}
                  onClick={() => void handleApply(c)}
                >
                  {busyId === c.id ? <Loader2 className="h-3 w-3 animate-spin" /> : <Wand2 className="h-3 w-3" />}
                  {c.configured ? t('agents.reapply') : t('agents.apply')}
                </Button>
              )}
              {c.configured && loopback && (
                <Button
                  size="sm"
                  variant="outline"
                  className="h-7 rounded-full text-xs"
                  disabled={busyId !== null}
                  onClick={() => void handleRestore(c)}
                >
                  <RotateCcw className="h-3 w-3" />
                  {t('agents.restore')}
                </Button>
              )}
              <Button
                size="sm"
                variant="outline"
                className="h-7 rounded-full text-xs"
                disabled={busyId !== null}
                onClick={() => void handleViewTemplate(c)}
              >
                <FileCode2 className="h-3 w-3" />
                {t('agents.template')}
              </Button>
            </div>
          </div>
        ))}
      </section>

      <Dialog open={!!tplDialog} onOpenChange={(v) => !v && setTplDialog(null)}>
        <DialogContent className="max-w-[640px]" showCloseButton>
          <DialogHeader>
            <DialogTitle>{t('agents.templateTitle', {label: tplDialog?.label ?? ''})}</DialogTitle>
            <DialogDescription>{t('agents.templateDesc')}</DialogDescription>
          </DialogHeader>
          <DialogBody className="max-h-[min(75vh,640px)]">
            <div className="space-y-3 px-5 pb-5">
              <div className="flex justify-end">
                {tplDialog && (
                  <CopyButton
                    value={tplDialog.content}
                    label={t('agents.copyConfig')}
                    size="sm"
                    showLabel
                    variant="outline"
                    className="h-7 rounded-full px-3 text-xs"
                  />
                )}
              </div>
              <pre className="scroll-slim max-h-[60vh] overflow-auto rounded-xl bg-muted p-3 font-mono text-[11px] leading-5">
                {tplDialog?.content}
              </pre>
            </div>
          </DialogBody>
        </DialogContent>
      </Dialog>
    </div>
  );
}
