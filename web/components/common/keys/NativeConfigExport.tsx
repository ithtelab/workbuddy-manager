'use client';

import {useId, useRef, useState} from 'react';
import {Check, Copy, Download, FileJson, Loader2, LockKeyhole} from 'lucide-react';
import {Button} from '@/components/ui/button';
import {keyApi} from '@/lib/api';
import {copyText} from '@/lib/format';
import {tp} from '@/lib/i18n';
import {useT} from '@/lib/i18n/provider';
import type {Realm} from '@/lib/realm-context';
import {notify} from '@/lib/toast';

export type NativeClient = 'opencode' | 'claude-code';

interface Props {
  client: NativeClient;
  token: string;
  baseUrl: string;
  boundRealm: Realm | '';
  initialRealm: Realm;
}

// 文件名由目标客户端决定。配置包含密钥，只在点击下载时创建短暂的本地对象。
function downloadConfig(filename: string, json: string) {
  const link = document.createElement('a');
  const url = URL.createObjectURL(new Blob([json], {type: 'application/json'}));
  try {
    link.href = url;
    link.download = filename;
    document.body.appendChild(link);
    link.click();
  } finally {
    link.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  }
}

/** 新建密钥弹窗内的原生 JSON 导出。切换客户端、密钥或版本都会卸载上一份结果。 */
export function NativeConfigExport({client, token, baseUrl, boundRealm, initialRealm}: Props) {
  const t = useT();
  const group = useId();
  const [selected, setSelected] = useState(initialRealm);
  const realm = boundRealm || selected;

  return (
    <div className="min-w-0 space-y-2 border-t pt-2 sm:space-y-3 sm:pt-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="text-xs font-medium" id={group}>{t('keys.realm')}</span>
        {boundRealm ? (
          <span className="inline-flex items-center gap-1.5 rounded-full bg-muted px-3 py-1.5 text-xs">
            <LockKeyhole className="size-3.5 text-muted-foreground" aria-hidden />
            {boundRealm === 'cn' ? t('realm.cn') : t('realm.global')}
          </span>
        ) : (
          <div role="radiogroup" aria-labelledby={group}
               className="flex max-w-full flex-wrap gap-1 rounded-2xl bg-muted p-1">
            {(['cn', 'global'] as const).map((edition) => (
              <label key={edition} className="flex min-w-0 flex-auto cursor-pointer">
                <input className="peer sr-only" type="radio" name={group} value={edition}
                       checked={selected === edition} onChange={() => setSelected(edition)} />
                <span className="flex min-h-8 flex-1 items-center justify-center rounded-xl px-2 text-center text-xs font-medium text-muted-foreground peer-checked:bg-background peer-checked:text-foreground peer-checked:shadow-xs peer-focus-visible:ring-2 peer-focus-visible:ring-ring sm:px-3">
                  {edition === 'cn' ? t('realm.cn') : t('realm.global')}
                </span>
              </label>
            ))}
          </div>
        )}
      </div>
      <ConfigFile key={`${client}-${realm}`} client={client} token={token} baseUrl={baseUrl} realm={realm} />
    </div>
  );
}

function ConfigFile({client, token, baseUrl, realm}: Pick<Props, 'client' | 'token' | 'baseUrl'> & {realm: Realm}) {
  const t = useT();
  const filename = client === 'opencode' ? 'opencode.json' : 'settings.json';
  const [json, setJson] = useState<string | null>(null);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState('');
  const sending = useRef(false);
  const focusResult = useRef(false);

  async function generate(button: HTMLButtonElement) {
    if (!token || sending.current) return;
    sending.current = true;
    setPending(true);
    setError('');
    try {
      // 由服务端按这把密钥的分组、版本、白名单生成。不要复用表单中的跨版本模型。
      const result = await keyApi.exportConfig({client, token, baseUrl, realm});
      const config = result.settings_config;
      if (result.client !== client || result.realm !== realm || result.filename !== filename
          || !config || typeof config !== 'object' || Array.isArray(config) || !Object.keys(config).length) {
        setError(t('keys.exportInvalid'));
        return;
      }
      // 切换到结果时只接续原按钮的焦点，不打断已经移到其他位置的用户。
      focusResult.current = document.activeElement === button;
      setJson(JSON.stringify(config, null, 2));
    } catch (e) {
      // 只翻译已知的密钥状态。网关可能回显请求，不能把任意响应正文放进 UI。
      const response = (e as {response?: {status?: number; data?: {detail?: unknown}}} | null)?.response;
      const detail = response?.data?.detail;
      if (response?.status === 403) {
        setError(detail === '密钥已停用或过期，无法导出配置' || detail === '找不到可导出的面板密钥'
          ? tp(detail) : t('error.forbidden'));
      } else {
        setError(response?.status === 409 ? t('keys.exportUnavailable') : t('keys.exportFailed'));
      }
    } finally {
      sending.current = false;
      setPending(false);
    }
  }

  async function copy() {
    if (!json) return;
    if (await copyText(json).catch(() => false)) notify.ok(t('common.copiedToClipboard'));
    else notify.err(t('common.copyFailed'), t('keys.exportCopyFallback'));
  }

  return (
    <div className="flex flex-col gap-2">
      <p className={`text-xs leading-relaxed text-muted-foreground${json ? ' order-last' : ''}`}>
        {t('keys.exportNativeHint', {filename})}
      </p>
      {error && <p role="alert" className="text-xs text-destructive">{error}</p>}
      {json ? (
        <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl bg-muted p-2 sm:p-3">
          <div role="status" tabIndex={-1} className="min-w-0 space-y-1 rounded-md focus-visible:ring-2 focus-visible:ring-ring"
               ref={(node) => {
                 if (node && focusResult.current) {
                   focusResult.current = false;
                   node.focus({preventScroll: true});
                   node.parentElement?.scrollIntoView?.({block: 'nearest'});
                 }
               }}>
            <div className="flex items-center gap-1.5 text-sm font-medium">
              <Check className="size-4 shrink-0 text-emerald-600 dark:text-emerald-400" aria-hidden />
              {filename}
            </div>
            <p className="text-xs leading-relaxed text-muted-foreground">{t('keys.exportSecretHint')}</p>
          </div>
          <div className="flex w-full flex-wrap gap-2 sm:w-auto">
            <Button type="button" variant="outline" size="sm"
                    className="h-9 flex-1 rounded-full text-xs" onClick={() => void copy()}>
              <Copy className="size-3.5" aria-hidden />
              {t('common.copy')}
            </Button>
            <Button type="button" size="sm" className="h-9 flex-1 rounded-full text-xs"
                    onClick={() => {
                      try { downloadConfig(filename, json); }
                      catch { notify.err(t('keys.exportDownloadFailed')); }
                    }}>
              <Download className="size-3.5" aria-hidden />
              {t('keys.exportDownload')}
            </Button>
          </div>
        </div>
      ) : (
        <Button type="button" size="sm" disabled={!token} aria-busy={pending} aria-disabled={pending}
                className="h-9 w-full self-start rounded-full text-xs aria-disabled:opacity-60 sm:w-auto"
                onClick={(e) => void generate(e.currentTarget)}>
          {pending ? <Loader2 className="size-4 motion-safe:animate-spin" aria-hidden />
            : <FileJson className="size-4" aria-hidden />}
          {pending ? t('common.loading') : t('keys.exportGenerate')}
        </Button>
      )}
    </div>
  );
}
