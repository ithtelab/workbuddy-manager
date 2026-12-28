'use client';

import {Fragment, memo, useEffect} from 'react';
import {useRouter} from 'next/navigation';
import {ManagementBar} from '@/components/common/layout/ManagementBar';
import {CommandPalette} from '@/components/common/layout/CommandPalette';
import {WhatsNewDialog} from '@/components/common/layout/WhatsNewDialog';
import {LanguageToggle} from '@/components/common/layout/LanguageToggle';
import {RealmToggle} from '@/components/common/layout/RealmToggle';
import {RealmProvider} from '@/lib/realm-context';
import {useAuth} from '@/lib/auth-context';
import {useT} from '@/lib/i18n/provider';
import {LoadError} from '@/components/common/states/LoadError';

const MemoizedManagementBar = memo(ManagementBar);

export default function MainLayout({
  children,
}: {
  children: React.ReactNode
}) {
  const {me, anonymous, verifyingIdentity, refresh} = useAuth();
  const router = useRouter();
  const t = useT();

  useEffect(() => {
    if (anonymous) router.replace('/login');
  }, [anonymous, router]);

  // 首次校验尚未成功时不要启动受保护页面的请求，也不要凭旧缓存展示个人数据。
  // 网络恢复后只重查当前会话，保留原来的路径、筛选条件和链接。
  if (!me) {
    return (
      <main className="bg-background flex min-h-svh flex-col p-4 sm:p-6">
        <div className="flex justify-end"><LanguageToggle /></div>
        <div className="m-auto w-full max-w-sm py-6">
          {verifyingIdentity || anonymous ? (
            <p role="status" className="text-muted-foreground text-center text-sm">{t('common.loading')}</p>
          ) : (
            <LoadError
              variant="page"
              message={t('login.verifyFailed')}
              hint={t('login.verifyHint')}
              onRetry={() => void refresh()}
            />
          )}
        </div>
      </main>
    );
  }

  return (
    <RealmProvider>
      <div className="min-h-screen flex flex-col">
        <MemoizedManagementBar />
        <div className="flex flex-1 flex-col">
          <div className="@container/main flex flex-1 flex-col gap-2">
            <div className="flex min-h-0 flex-1 flex-col px-4 pt-12 py-8 sm:px-6 md:px-8 lg:px-12">
              <div className="mx-auto flex min-h-0 w-full max-w-7xl flex-1 flex-col gap-4 pb-24 md:gap-6">
                {/*
                  版本切换固定在右上角：底栏是照 LDC 原样保留的，控件不往那里加。
                  移动端只显示图标（compact），避免窄屏被它占掉一行。

                  命令面板（⌘K）挂在同一行，且放在最左：它是**入口**，语言与版本是
                  **状态**，入口排在状态前面才符合扫读顺序。放在布局里而不是某一页里，
                  是因为它必须在每一页都能按得出来（快捷键监听也挂在它自己身上）。
                */}
                <div className="flex flex-wrap items-center justify-end gap-2">
                  <CommandPalette />
                  <LanguageToggle />
                  <RealmToggle />
                </div>
                {/* 分块尚未就绪时让 React 在 Fragment 处重试，而非重复水合外层容器。
                    保持与语言上下文在同一水合边界，避免切到浏览器语言后再接管中文首屏。 */}
                <Fragment>{children}</Fragment>
              </div>
            </div>
          </div>
        </div>
      </div>
      {/* 升级后的「本次更新」公告：每个版本只弹一次（按 localStorage 记录的版本号）。 */}
      <WhatsNewDialog />
    </RealmProvider>
  );
}
