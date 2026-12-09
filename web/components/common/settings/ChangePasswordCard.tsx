'use client';

import {useState} from 'react';
import type React from 'react';
import {KeyRound, Loader2, ShieldCheck} from 'lucide-react';
import {notify} from '@/lib/toast';
import {useI18n} from '@/lib/i18n/provider';
import {qoderApi, errText} from '@/lib/api';
import {Button} from '@/components/ui/button';
import {Input} from '@/components/ui/input';
import {Label} from '@/components/ui/label';

/** 修改面板管理员登录密码卡片 */
export function ChangePasswordCard() {
  const {t} = useI18n();
  const [curPwd, setCurPwd] = useState('');
  const [newPwd, setNewPwd] = useState('');
  const [pwdBusy, setPwdBusy] = useState(false);

  async function handleChangePassword(e: React.FormEvent) {
    e.preventDefault();
    if (!curPwd || !newPwd) return;
    setPwdBusy(true);
    try {
      await qoderApi.changePassword(curPwd, newPwd);
      setCurPwd('');
      setNewPwd('');
      notify.ok(t('settings.pwdChanged'));
    } catch (err) {
      notify.err(errText(err));
    } finally {
      setPwdBusy(false);
    }
  }

  return (
    <section className="space-y-4 rounded-[20px] bg-muted p-5">
      <div className="flex items-center gap-2 text-sm font-medium">
        <KeyRound className="h-4 w-4" />
        {t('settings.changePwdTitle')}
      </div>
      <form onSubmit={handleChangePassword} className="grid max-w-md gap-3">
        <div className="space-y-1">
          <Label className="text-xs text-muted-foreground">{t('settings.currentPwd')}</Label>
          <Input
            type="password"
            autoComplete="current-password"
            value={curPwd}
            onChange={(e) => setCurPwd(e.target.value)}
            className="bg-background"
          />
        </div>
        <div className="space-y-1">
          <Label className="text-xs text-muted-foreground">{t('settings.newPwd')}</Label>
          <Input
            type="password"
            autoComplete="new-password"
            value={newPwd}
            onChange={(e) => setNewPwd(e.target.value)}
            className="bg-background"
          />
        </div>
        <div>
          <Button type="submit" size="sm" className="rounded-full" disabled={pwdBusy || !curPwd || !newPwd}>
            {pwdBusy ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <ShieldCheck className="h-3.5 w-3.5" />}
            {t('settings.updatePwd')}
          </Button>
        </div>
      </form>
    </section>
  );
}
