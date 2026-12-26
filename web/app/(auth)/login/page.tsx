'use client';

import {useEffect, useState} from 'react';
import {useRouter} from 'next/navigation';
import {Bot, Loader2, LogIn} from 'lucide-react';
import {errText} from '@/lib/api';
import {useAuth} from '@/lib/auth-context';
import {Button} from '@/components/ui/button';
import {Input} from '@/components/ui/input';
import {Label} from '@/components/ui/label';
import {LanguageToggle} from '@/components/common/layout/LanguageToggle';
import {useT} from '@/lib/i18n/provider';

export default function LoginPage() {
  const {me, loading, login} = useAuth();
  const router = useRouter();
  const t = useT();
  const [missing, setMissing] = useState<'username' | 'password' | null>(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  // 会话过期跳转（`api.ts` 的 401 拦截器会带 `?expired=1`）。读
  // `window.location.search` 而不是 `useSearchParams`：静态导出下后者必须包一层
  // Suspense，为一行提示不值得改整页结构。
  const [expired, setExpired] = useState(false);
  // 静态导出的页在 JS 到位前是原生表单；此时提交会走浏览器默认 GET，把
  // ?username=…&password=… 写进地址栏（浏览记录 / 反代日志 / Referer）。
  // 挂载前禁用提交按钮，并给 form 加 method="post" 作为第二道保险。
  const [ready, setReady] = useState(false);

  useEffect(() => setReady(true), []);

  useEffect(() => {
    if (!loading && me) router.replace('/dashboard');
  }, [loading, me, router]);

  useEffect(() => {
    if (typeof window === 'undefined') return;
    setExpired(new URLSearchParams(window.location.search).get('expired') === '1');
  }, []);

  async function submit(e: React.FormEvent<HTMLFormElement>) {
    e.preventDefault();
    if (busy) return;
    setError('');

    // 使用非受控输入。浏览器和密码管理器有时只改 DOM，不派发 input 事件。
    // 受控组件在切换语言、会话校验完成等重新渲染时会用空 state 抹掉这些值。
    const form = e.currentTarget;
    const data = new FormData(form);
    const finalUser = String(data.get('username') ?? '').trim();
    const finalPass = String(data.get('password') ?? '');
    if (!finalUser || !finalPass) {
      const field = !finalUser ? 'username' : 'password';
      setMissing(field);
      form.querySelector<HTMLInputElement>('#' + field)?.focus();
      return;
    }

    setMissing(null);
    setBusy(true);
    try {
      await login(finalUser, finalPass);
      router.replace('/dashboard');
    } catch (err) {
      setError(errText(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="bg-background relative flex min-h-svh flex-col items-center justify-center gap-6 p-6 md:p-10">
      {/* 未登录也要能换语言：看不懂当前语言的人得先能切过去 */}
      <div className="absolute right-4 top-4">
        <LanguageToggle />
      </div>
      <div className="w-full max-w-sm motion-safe:animate-in motion-safe:fade-in motion-safe:slide-in-from-bottom-3 motion-safe:duration-300">
        <div className="mb-6 flex flex-col items-center gap-3 text-center">
          <div className="grid h-11 w-11 place-items-center rounded-2xl bg-primary text-primary-foreground">
            <Bot className="h-5 w-5" />
          </div>
          <div className="space-y-1">
            <h1 className="text-lg font-semibold tracking-[-0.01em]">WorkBuddy Manager</h1>
            <p className="text-xs text-muted-foreground">
              {t('login.subtitle')}
            </p>
          </div>
        </div>

        <form
          onSubmit={submit}
          method="post"
          onInput={() => { setMissing(null); setError(''); }}
          className="rounded-[24px] bg-muted p-5"
        >
          <div className="space-y-4">
            <div className="space-y-1.5">
              <Label htmlFor="username" className="text-xs text-muted-foreground">
                {t('login.username')}
              </Label>
              <Input
                id="username"
                name="username"
                autoComplete="username"
                autoCapitalize="none"
                spellCheck={false}
                aria-invalid={missing === 'username'}
                aria-describedby={missing === 'username' ? 'login-error' : undefined}
                placeholder={t('login.usernamePlaceholder')}
                className="bg-background"
              />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="password" className="text-xs text-muted-foreground">
                {t('login.password')}
              </Label>
              <Input
                id="password"
                name="password"
                type="password"
                autoComplete="current-password"
                aria-invalid={missing === 'password'}
                aria-describedby={missing === 'password' ? 'login-error' : undefined}
                placeholder={t('login.passwordPlaceholder')}
                className="bg-background"
              />
            </div>

            {expired && !error && !missing && (
              <p role="status" className="text-xs text-amber-800 dark:text-amber-400">{t('login.expiredHint')}</p>
            )}

            {(missing || error) && (
              <p id="login-error" role="alert" className="text-xs break-words text-destructive">
                {missing ? t('login.emptySubmit') : error}
              </p>
            )}

            {/* 登录失败才提示初始密码在哪：issue #179 —— 随机密码只打印一次，
                日志被轮转 / 安装脚本没抓到 / 用户翻不过日志，都会让人彻底卡在
                登录页外面。指路到那份落盘文件是唯一能自救的办法。成功登录就
                永远看不到这行，所以不打扰老用户。 */}
            {error && (
              <p className="text-xs break-words text-muted-foreground">{t('login.initialPwdHint')}</p>
            )}

            <Button type="submit" disabled={busy || !ready} className="w-full rounded-full">
              {busy ? <Loader2 className="h-4 w-4 animate-spin" /> : <LogIn className="h-4 w-4" />}
              {t('login.submit')}
            </Button>
          </div>
        </form>

        <p className="mt-6 text-center text-xs text-muted-foreground">
          {t('login.legal')}
        </p>
      </div>
    </div>
  );
}
