'use client';

import {useEffect, useRef, useState} from 'react';
import {KeyRound, Plus, Trash2, Ban, CircleCheck, Pencil, Copy, Check, Loader2} from 'lucide-react';
import {useHeartbeat} from '@/lib/use-heartbeat';
import {useAsyncAll} from '@/lib/use-async-data';
import {notify} from '@/lib/toast';
import {keyApi, errText} from '@/lib/api';
import {BASE_PATH} from '@/lib/base-path';
import type {ApiKey} from '@/lib/types';
import {copyText, fmtDateTime, fmtNumber} from '@/lib/format';
import {PageHeader} from '@/components/common/layout/PageHeader';
import {PageSectionTabs} from '@/components/common/layout/PageSectionTabs';
import {EmptyState} from '@/components/common/layout/EmptyState';
import {ConfirmDialog} from '@/components/common/layout/ConfirmDialog';
import {ModelWhitelistInput} from '@/components/common/keys/ModelWhitelistInput';
import {LoadError} from '@/components/common/states/LoadError';
import {SkeletonBar} from '@/components/common/states/SkeletonBar';
import {useAuth} from '@/lib/auth-context';
import {useRealm, type Realm} from '@/lib/realm-context';
import {Button} from '@/components/ui/button';
import {CopyButton} from '@/components/ui/copy-button';
import {useT} from '@/lib/i18n/provider';
import {RichText} from '@/lib/i18n/rich-text';
import {Badge} from '@/components/ui/badge';
import {Input} from '@/components/ui/input';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import {Label} from '@/components/ui/label';
import {Switch} from '@/components/ui/switch';
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/animate-ui/radix/dialog';
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table';

interface FormState {
  name: string;
  realm: Realm | '';
  models: string;
  note: string;
  customToken: string;
}

const emptyForm: FormState = {
  name: '',
  realm: 'cn',
  models: '',
  note: '',
  customToken: '',
};

function toModels(v: string): string[] {
  const out: string[] = [];
  const seen = new Set<string>();
  for (const part of v.split(/[\n,]/)) {
    const clean = part.trim().replace(/^(?:global|intl|cn):/i, '').trim();
    if (!clean) continue;
    const low = clean.toLowerCase();
    if (!seen.has(low)) {
      seen.add(low);
      out.push(clean);
    }
  }
  return out;
}

type KeyWithNote = ApiKey & {note?: string};

export default function KeysPage() {
  const t = useT();
  const {isAdmin} = useAuth();
  const {realm} = useRealm();

  const {
    values,
    errors,
    isInitialLoading,
    isInitialFailed,
    isRefreshing,
    reload,
  } = useAsyncAll(
    {keys: () => keyApi.list()},
    [],
    [],
    {cacheKey: 'keys:list'},
  );

  const keys = (values.keys ?? []) as KeyWithNote[];
  const keysFailed = 'keys' in errors;

  const [formOpen, setFormOpen] = useState(false);
  const [editing, setEditing] = useState<KeyWithNote | null>(null);
  const [form, setForm] = useState<FormState>(emptyForm);
  const [busy, setBusy] = useState(false);
  const [issued, setIssued] = useState<string | null>(null);
  const [revealing, setRevealing] = useState<number | null>(null);
  const [copiedId, setCopiedId] = useState<number | null>(null);
  const [revealed, setRevealed] = useState<{name: string; key: string} | null>(null);
  const [unknownModels, setUnknownModels] = useState<string[] | null>(null);
  const unknownRef = useRef<HTMLParagraphElement | null>(null);
  const submitting = useRef(false);
  const checkSeqRef = useRef(0);
  const copyTimerRef = useRef<number | null>(null);

  useEffect(() => () => {
    checkSeqRef.current += 1;
    if (copyTimerRef.current !== null) {
      window.clearTimeout(copyTimerRef.current);
      copyTimerRef.current = null;
    }
  }, []);

  useEffect(() => {
    if (unknownModels && unknownModels.length) {
      unknownRef.current?.scrollIntoView({block: 'nearest'});
    }
  }, [unknownModels]);

  useHeartbeat(reload, 60000);

  function openCreate() {
    checkSeqRef.current += 1;
    setEditing(null);
    setForm({...emptyForm, realm});
    setUnknownModels(null);
    setFormOpen(true);
  }

  function openEdit(k: KeyWithNote) {
    checkSeqRef.current += 1;
    setEditing(k);
    setForm({
      name: k.name,
      realm: k.realm || '',
      models: (k.models || []).join(', '),
      note: k.note || '',
      customToken: '',
    });
    setUnknownModels(null);
    setFormOpen(true);
  }

  async function submit() {
    if (submitting.current) return;
    if (!form.name.trim()) {
      notify.err(t('keys.nameRequired'));
      return;
    }
    submitting.current = true;
    setBusy(true);
    try {
      const payload: Record<string, unknown> = {
        name: form.name.trim(),
        models: toModels(form.models),
        note: form.note.trim().slice(0, 120),
        realm: editing || form.realm === '' ? form.realm : realm,
      };
      if (!editing && form.customToken.trim()) {
        payload.custom_token = form.customToken.trim();
      }

      if (editing) {
        await keyApi.update(editing.id, payload as Partial<ApiKey>);
        notify.ok(t('keys.keyUpdated'));
      } else {
        const created = await keyApi.create(payload as Partial<ApiKey>);
        notify.ok(t('keys.keyCreated'));
        if (created.key) {
          setIssued(created.key);
        }
      }
      setFormOpen(false);
      if (!(await reload())) {
        notify.warn(t('keys.createdButRefreshFailed'), t('keys.createdButRefreshFailedHint'));
      }
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setBusy(false);
      submitting.current = false;
    }
  }

  async function toggle(k: KeyWithNote) {
    try {
      await keyApi.update(k.id, {enabled: !k.enabled});
      notify.ok(k.enabled ? t('keys.disabled') : t('keys.enabled'));
      reload();
    } catch (e) {
      notify.err(errText(e));
    }
  }

  async function copyKey(k: KeyWithNote) {
    if (revealing !== null) return;
    setRevealing(k.id);
    try {
      const r = await keyApi.reveal(k.id);
      if (await copyText(r.key)) {
        notify.ok(t('keys.keyCopied'), r.name || k.name);
        setCopiedId(k.id);
        if (copyTimerRef.current !== null) window.clearTimeout(copyTimerRef.current);
        copyTimerRef.current = window.setTimeout(() => {
          copyTimerRef.current = null;
          setCopiedId(null);
        }, 1500);
      } else {
        setRevealed({name: r.name || k.name, key: r.key});
      }
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setRevealing(null);
    }
  }

  const baseUrl =
    typeof window !== 'undefined' ? `${window.location.origin}${BASE_PATH}` : '';

  const header = (
    <>
      <PageHeader
        title={t('keys.title')}
        description={t('keys.qoderDesc')}
        actions={
          <>
            {isAdmin && (
              <Button size="sm" className="rounded-full" onClick={openCreate}>
                <Plus />
                {t('keys.newKey')}
              </Button>
            )}
          </>
        }
      />
      <PageSectionTabs />
    </>
  );

  if (isInitialFailed || isInitialLoading) {
    return (
      <div className="flex flex-col gap-4 md:gap-6">
        {header}
        {isInitialFailed ? <LoadError variant="page" onRetry={reload} /> : <KeysSkeleton />}
      </div>
    );
  }

  return (
    <div className="flex flex-col gap-4 md:gap-6" aria-busy={isRefreshing}>
      {header}

      {keysFailed && <LoadError message={t('state.partialFailed')} onRetry={reload} />}

      <section className="overflow-hidden rounded-[20px] bg-muted">
        <Table>
          <TableHeader>
            <TableRow className="border-b border-border/60 hover:bg-transparent">
              <TableHead className="pl-4 text-[11px] text-muted-foreground">{t('metric.name')}</TableHead>
              <TableHead className="text-[11px] text-muted-foreground">{t('keys.colPrefix')}</TableHead>
              <TableHead className="text-[11px] text-muted-foreground">{t('accounts.colStatus')}</TableHead>
              <TableHead className="text-[11px] text-muted-foreground">{t('keys.realm')}</TableHead>
              <TableHead className="text-[11px] text-muted-foreground">{t('keys.colWhitelist')}</TableHead>
              <TableHead className="text-[11px] text-muted-foreground">{t('keys.colUsage')}</TableHead>
              <TableHead className="text-[11px] text-muted-foreground">{t('keys.colLastUsed')}</TableHead>
              {isAdmin && (
                <TableHead className="pr-4 text-right text-[11px] text-muted-foreground">
                  {t('accounts.colActions')}
                </TableHead>
              )}
            </TableRow>
          </TableHeader>
          <TableBody>
            {keys.map((k) => {
              const models = k.models || [];
              return (
                <TableRow key={k.id} className="border-b border-border/40">
                  <TableCell className="pl-4 text-sm font-medium">
                    <div>{k.name}</div>
                    {k.note ? (
                      <div className="mt-0.5 text-[11px] font-normal text-muted-foreground">{k.note}</div>
                    ) : null}
                  </TableCell>
                  <TableCell className="font-mono text-xs text-muted-foreground">{k.prefix}</TableCell>
                  <TableCell>
                    {!k.enabled ? (
                      <Badge variant="secondary" className="rounded-full text-muted-foreground">
                        {t('keys.badgeDisabled')}
                      </Badge>
                    ) : (
                      <Badge variant="secondary" className="rounded-full text-emerald-600 dark:text-emerald-400">
                        {t('keys.badgeOk')}
                      </Badge>
                    )}
                  </TableCell>
                  <TableCell>
                    {k.realm === 'global' ? (
                      <Badge variant="secondary" className="rounded-full text-[10px]">
                        {t('realm.global')}
                      </Badge>
                    ) : k.realm === 'cn' ? (
                      <Badge variant="secondary" className="rounded-full text-[10px]">
                        {t('realm.cn')}
                      </Badge>
                    ) : (
                      <span
                        className="text-[10px] text-amber-600 dark:text-amber-400"
                        title={t('keys.realmUnsetTitle')}
                      >
                        {t('keys.realmUnset')}
                      </span>
                    )}
                  </TableCell>
                  <TableCell className="text-xs">
                    {models.length === 0 ? (
                      <span className="text-muted-foreground">{t('keys.modelsAll')}</span>
                    ) : (
                      <div
                        className="flex flex-wrap gap-1"
                        title={models.join(', ')}
                      >
                        {models.slice(0, 3).map((m) => (
                          <Badge key={m} variant="outline" className="rounded-full font-mono text-[10px] font-normal">
                            {m}
                          </Badge>
                        ))}
                        {models.length > 3 && (
                          <span className="text-[10px] text-muted-foreground">+{models.length - 3}</span>
                        )}
                      </div>
                    )}
                  </TableCell>
                  <TableCell className="text-xs tabular-nums">
                    <span className="flex flex-col">
                      <span className="text-foreground">{fmtNumber(k.used_tokens)}</span>
                      {k.used_credit > 0 && (
                        <span className="text-[10px] text-muted-foreground">
                          {t('keys.usedCreditUnit', {n: k.used_credit.toFixed(2)})}
                        </span>
                      )}
                    </span>
                  </TableCell>
                  <TableCell className="text-xs text-muted-foreground">
                    {k.last_used_at ? (
                      fmtDateTime(k.last_used_at)
                    ) : (
                      <span className="text-muted-foreground/70">{t('keys.neverUsed')}</span>
                    )}
                  </TableCell>
                  {isAdmin && (
                    <TableCell className="pr-4">
                      <div className="flex justify-end gap-1">
                        <Button
                          variant="ghost"
                          size="icon"
                          className="h-7 w-7 rounded-md"
                          title={t('keys.copyKey')}
                          aria-label={t('keys.copyKey')}
                          disabled={revealing !== null}
                          onClick={() => void copyKey(k)}
                        >
                          {revealing === k.id ? (
                            <Loader2 className="h-3.5 w-3.5 animate-spin" />
                          ) : copiedId === k.id ? (
                            <Check className="h-3.5 w-3.5 text-emerald-600 dark:text-emerald-400" />
                          ) : (
                            <Copy className="h-3.5 w-3.5" />
                          )}
                        </Button>
                        <Button
                          variant="ghost"
                          size="icon"
                          className="h-7 w-7 rounded-md"
                          title={t('keys.edit')}
                          onClick={() => openEdit(k)}
                        >
                          <Pencil className="h-3.5 w-3.5" />
                        </Button>
                        <Button
                          variant="ghost"
                          size="icon"
                          className="h-7 w-7 rounded-md"
                          title={k.enabled ? t('keys.disable') : t('keys.enable')}
                          onClick={() => toggle(k)}
                        >
                          {k.enabled ? <Ban className="h-3.5 w-3.5" /> : <CircleCheck className="h-3.5 w-3.5" />}
                        </Button>
                        <ConfirmDialog
                          title={t('keys.deleteTitle')}
                          description={t('keys.deleteDesc', {name: k.name})}
                          contentClassName="max-w-[min(380px,calc(100%-2rem))] sm:max-w-[380px]"
                          confirmText={t('keys.delete')}
                          destructive
                          onConfirm={async () => {
                            await keyApi.remove(k.id);
                            notify.ok(t('keys.deleted'));
                            reload();
                          }}
                          trigger={
                            <Button
                              variant="ghost"
                              size="icon"
                              className="h-7 w-7 rounded-md text-red-500 hover:text-red-600"
                              title={t('keys.delete')}
                            >
                              <Trash2 className="h-3.5 w-3.5" />
                            </Button>
                          }
                        />
                      </div>
                    </TableCell>
                  )}
                </TableRow>
              );
            })}
          </TableBody>
        </Table>

        {!keys.length && !keysFailed && (
          <EmptyState
            icon={KeyRound}
            title={t('keys.emptyTitle')}
            description={t('keys.emptyDesc')}
            className="flex flex-col items-center justify-center py-16 text-center"
          >
            {isAdmin && (
              <Button className="mt-4 rounded-full" onClick={openCreate}>
                <Plus />
                {t('keys.newKey')}
              </Button>
            )}
          </EmptyState>
        )}
      </section>

      {/* 新建 / 编辑密钥 */}
      <Dialog open={formOpen} onOpenChange={setFormOpen}>
        <DialogContent className="max-w-[520px]">
          <DialogHeader>
            <DialogTitle>{editing ? t('keys.editTitle') : t('keys.createTitle')}</DialogTitle>
            <DialogDescription>
              {editing ? t('keys.editDesc') : t('keys.createDesc')}
            </DialogDescription>
          </DialogHeader>
          <DialogBody className="max-h-[min(70vh,560px)]">
            <div className="space-y-4 px-6 pb-2">
              <div className="space-y-1.5">
                <Label className="text-[11px] text-muted-foreground">{t('keys.name')}</Label>
                <Input
                  value={form.name}
                  onChange={(e) => setForm({...form, name: e.target.value})}
                  placeholder={t('keys.namePlaceholder')}
                />
              </div>

              <div className="space-y-1.5">
                <Label className="text-[11px] text-muted-foreground">{t('keys.realmLimit')}</Label>
                {editing ? (
                  <>
                    <Select
                      value={form.realm || '__all__'}
                      onValueChange={(v) =>
                        setForm({...form, realm: (v === '__all__' ? '' : v) as FormState['realm']})
                      }
                    >
                      <SelectTrigger aria-label={t('keys.realm')}>
                        <SelectValue />
                      </SelectTrigger>
                      <SelectContent>
                        <SelectItem value="cn">{t('keys.realmCnOnly')}</SelectItem>
                        <SelectItem value="global">{t('keys.realmGlobalOnly')}</SelectItem>
                        <SelectItem value="__all__">{t('keys.realmAll')}</SelectItem>
                      </SelectContent>
                    </Select>
                    <p className="text-[11px] leading-4 text-muted-foreground">
                      {form.realm === ''
                        ? t('keys.realmUnlimitedDesc')
                        : form.realm === 'global'
                          ? t('keys.realmGlobalDesc')
                          : t('keys.realmCnDesc')}
                    </p>
                  </>
                ) : (
                  <>
                    <div className="flex flex-wrap items-center gap-1.5 rounded-lg bg-muted px-3 py-2">
                      <Badge
                        variant="secondary"
                        className={
                          'rounded-full text-[10px] ' +
                          (form.realm === ''
                            ? ''
                            : realm === 'global'
                              ? 'text-blue-600 dark:text-blue-400'
                              : 'text-emerald-600 dark:text-emerald-400')
                        }
                      >
                        {form.realm === ''
                          ? t('keys.realmUnset')
                          : realm === 'global'
                            ? t('realm.global')
                            : t('realm.cn')}
                      </Badge>
                      <span className="text-[11px] leading-4 text-muted-foreground">
                        {form.realm === '' ? t('keys.realmUnlimitedOn') : t('keys.realmFollowsPage')}
                      </span>
                    </div>
                    <label
                      htmlFor="key-realm-unlimited"
                      className="mt-1.5 flex cursor-pointer items-center gap-1.5 text-[11px] text-muted-foreground"
                    >
                      <Switch
                        id="key-realm-unlimited"
                        checked={form.realm === ''}
                        disabled={!isAdmin}
                        onCheckedChange={(on) => setForm({...form, realm: on ? '' : realm})}
                      />
                      {t('keys.realmAll')}
                    </label>
                  </>
                )}
              </div>

              <div className="space-y-1.5">
                <Label className="text-[11px] text-muted-foreground">{t('keys.modelWhitelist')}</Label>
                <ModelWhitelistInput
                  value={form.models}
                  realm={form.realm}
                  placeholder={t('keys.whitelistPlaceholder')}
                  onChange={(next) => {
                    checkSeqRef.current += 1;
                    setForm({...form, models: next});
                    setUnknownModels(null);
                  }}
                  onEdit={() => {
                    checkSeqRef.current += 1;
                    setUnknownModels(null);
                  }}
                  onBlur={async (next) => {
                    const seq = ++checkSeqRef.current;
                    const names = toModels(next);
                    if (!names.length) {
                      setUnknownModels([]);
                      return;
                    }
                    try {
                      const r = await keyApi.checkModels(names, form.realm || '');
                      if (seq !== checkSeqRef.current) return;
                      setUnknownModels(r.checked ? r.unknown : null);
                    } catch {
                      if (seq === checkSeqRef.current) setUnknownModels(null);
                    }
                  }}
                />
                {unknownModels !== null && unknownModels.length > 0 && (
                  <p
                    ref={unknownRef}
                    className="text-[10px] leading-4 text-amber-600 dark:text-amber-400"
                  >
                    {t('keys.modelsUnknown', {names: unknownModels.join(t('common.listSeparator'))})}
                  </p>
                )}
                <p className="text-[11px] leading-4 text-muted-foreground">
                  <RichText text={t('keys.whitelistHint')} />
                </p>
              </div>

              <div className="space-y-1.5">
                <Label className="text-[11px] text-muted-foreground">{t('keys.noteLabel')}</Label>
                <Input
                  value={form.note}
                  maxLength={120}
                  placeholder={t('keys.notePlaceholder')}
                  onChange={(e) => setForm({...form, note: e.target.value})}
                />
              </div>

              {!editing && (
                <div className="space-y-1.5">
                  <Label className="text-[11px] text-muted-foreground">{t('keys.customTokenLabel')}</Label>
                  <Input
                    value={form.customToken}
                    placeholder={t('keys.customTokenPlaceholder')}
                    onChange={(e) => setForm({...form, customToken: e.target.value})}
                  />
                </div>
              )}
            </div>
          </DialogBody>
          <DialogFooter>
            <Button variant="outline" className="rounded-full" onClick={() => setFormOpen(false)}>
              {t('common.cancel')}
            </Button>
            <Button className="rounded-full" onClick={submit} disabled={busy}>
              {editing ? t('common.save') : t('keys.create')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* 新建成功展示完整密钥与接入地址 */}
      <Dialog open={!!issued} onOpenChange={(v) => { if (!v) setIssued(null); }}>
        <DialogContent className="w-[min(560px,calc(100vw-2rem))] max-w-[min(560px,calc(100vw-2rem))] sm:max-w-[min(560px,calc(100vw-2rem))]">
          <DialogHeader>
            <DialogTitle>{t('keys.createdTitle')}</DialogTitle>
            <DialogDescription>{t('keys.createdDesc')}</DialogDescription>
          </DialogHeader>
          <DialogBody>
            <div className="space-y-3 px-6 pb-3">
              <div className="flex items-center gap-2 rounded-2xl bg-muted p-3">
                <code className="min-w-0 flex-1 break-all font-mono text-xs">{issued}</code>
                <CopyButton value={issued || ''} size="sm" showLabel label={t('keys.copyKey')} />
              </div>
              <div className="space-y-1.5 text-[11px]">
                <div className="flex items-center gap-2">
                  <span className="w-24 shrink-0 text-muted-foreground">OpenAI Base</span>
                  <code className="min-w-0 flex-1 break-all font-mono">{baseUrl}/v1</code>
                  <CopyButton value={`${baseUrl}/v1`} title={t('keys.copyOpenAiBase')} />
                </div>
                <div className="flex items-center gap-2">
                  <span className="w-24 shrink-0 text-muted-foreground">Anthropic Base</span>
                  <code className="min-w-0 flex-1 break-all font-mono">{baseUrl}</code>
                  <CopyButton value={baseUrl} title={t('keys.copyAnthropicBase')} />
                </div>
              </div>
            </div>
          </DialogBody>
          <DialogFooter>
            <Button className="rounded-full" onClick={() => setIssued(null)}>
              {t('keys.savedIt')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* 剪贴板不可用时的明文展示弹窗 */}
      <Dialog open={!!revealed} onOpenChange={(v) => { if (!v) setRevealed(null); }}>
        <DialogContent className="w-[min(560px,calc(100vw-2rem))] max-w-[min(560px,calc(100vw-2rem))] sm:max-w-[min(560px,calc(100vw-2rem))]">
          <DialogHeader>
            <DialogTitle>{t('keys.revealTitle')}</DialogTitle>
            <DialogDescription>{t('keys.revealDesc')}</DialogDescription>
          </DialogHeader>
          <DialogBody>
            <div className="space-y-3 px-6 pb-3">
              <p className="break-all text-sm font-medium">{revealed?.name}</p>
              <div className="flex items-center gap-2 rounded-2xl bg-muted p-3">
                <code className="min-w-0 flex-1 break-all font-mono text-xs">{revealed?.key}</code>
                <CopyButton value={revealed?.key || ''} size="sm" showLabel label={t('keys.copyKey')} />
              </div>
            </div>
          </DialogBody>
          <DialogFooter>
            <Button className="rounded-full" onClick={() => setRevealed(null)}>
              {t('keys.savedIt')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}

function KeysSkeleton() {
  return (
    <section className="overflow-hidden rounded-[20px] bg-muted p-4">
      <SkeletonBar className="mb-4 h-4 w-28" />
      <div className="space-y-3">
        {Array.from({length: 4}, (_, i) => (
          <SkeletonBar key={i} className="h-11 w-full rounded-xl" />
        ))}
      </div>
    </section>
  );
}
