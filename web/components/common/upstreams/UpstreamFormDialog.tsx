'use client';

/**
 * 上游（账号池分组）的新增 / 编辑弹窗。
 *
 * 为什么抽成公共组件：这个表单有两个入口——「设置 → 上游」的管理面板，以及
 * 账号页的「添加分组」（分组的日常入口在账号页：加号、移号都在那儿发生）。
 * 两份拷贝会漂移，而这里每个字段都直接影响路由行为（地址错了请求打错地方、
 * 目录错了账号管到别的组去）。
 *
 * 账号页的简洁模式只需名称，可另行开启本分组的单账号接单。
 * 地址与目录由默认组推导，更多字段在「设置 → 上游」中编辑。
 *
 * 新增时的**建议值**：
 *   · 上游地址默认带出「默认分组」的地址（同址 = 与默认分组共用实例；
 *     api_key 留空时服务端自动沿用默认那把，见 server/upstreamsvc.forward_api_key）；
 *   · 账号目录默认带出默认分组目录的同级路径（跟随名称变化，手动改过就不再跟）。
 *
 * 编辑时**不回填明文 api_key**（接口只回脱敏值，见 routers/upstreams.py）：
 * 留空 = 不修改。
 */
import {useEffect, useId, useState} from 'react';

import {errText, upstreamsApi} from '@/lib/api';
import {useT} from '@/lib/i18n/provider';
import {notify} from '@/lib/toast';
import type {UpstreamEndpoint} from '@/lib/types';
import {Button} from '@/components/ui/button';
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/animate-ui/radix/dialog';
import {Input} from '@/components/ui/input';
import {Label} from '@/components/ui/label';
import {Switch} from '@/components/ui/switch';
import {Textarea} from '@/components/ui/textarea';

interface FormState {
  name: string;
  base_url: string;
  api_key: string;
  note: string;
  enabled: boolean;
  auth_dir: string;
  container: string;
}

const emptyForm: FormState = {
  name: '',
  base_url: '',
  api_key: '',
  note: '',
  enabled: true,
  auth_dir: '',
  container: '',
};

/**
 * 给分组建议一个账号目录：默认分组目录的同级、加名称后缀。
 *
 * 为什么要有建议值：「添加分组」的期望用法是**只填名称**——配套的账号目录
 * 是这个功能的落点（移动账号往哪放），留空会让分组收不了账号。只做路径拼接，
 * 不建目录（移动/加号时才会真的创建）。
 */
function suggestAuthDir(defaultDir: string, name: string): string {
  const base = (defaultDir || '').replace(/[\\/]+$/, '');
  if (!base) return '';
  const slug = (name || '').trim().replace(/[\\/:*?"<>|\s]+/g, '').slice(0, 32);
  return `${base}-${slug || 'new'}`;
}

// 现有分组由服务端判断（含目录符号链接）。新增或修改地址、目录时，按
// upstreamsvc.uses_local_group_pool 预览资格，最终仍由服务端核实。
function endpointKey(raw: string) {
  const value = raw.trim();
  if (!value) return '';
  try {
    const url = new URL(value.includes('://') ? value : `http://${value}`);
    if (url.protocol !== 'http:' && url.protocol !== 'https:') return '';
    const host = ['localhost', '[::1]'].includes(url.hostname) ? '127.0.0.1' : url.hostname;
    return `${url.protocol}//${host}:${url.port}${url.pathname.replace(/\/+$/, '')}`;
  } catch {
    return '';
  }
}

function directoryKey(raw: string) {
  const path = raw.trim();
  const windows = /^(?:[a-z]:[\\/]|\\\\)/i.test(path);
  if (!windows && !path.startsWith('/')) return '';
  const parts: string[] = [];
  for (const part of (windows ? path.toLowerCase().replaceAll('\\', '/') : path).split('/')) {
    if (!part || part === '.') continue;
    if (part === '..') parts.pop();
    else parts.push(part);
  }
  return '/' + parts.join('/');
}

function isLocalDraft(
  editing: UpstreamEndpoint | null, form: FormState, defaultBase: string, defaultDir: string,
) {
  if (editing?.is_default) return false;
  if (typeof editing?.local_group_pool === 'boolean' && editing.base_url === form.base_url
    && editing.auth_dir === form.auth_dir) return editing.local_group_pool;
  const base = endpointKey(form.base_url);
  const dir = directoryKey(form.auth_dir);
  return Boolean(base && dir && base === endpointKey(defaultBase) && dir !== directoryKey(defaultDir));
}

export function UpstreamFormDialog({
  open,
  onOpenChange,
  editing,
  onSaved,
  defaultUpstream,
  simple = false,
}: {
  open: boolean;
  onOpenChange: (v: boolean) => void;
  /** null = 新建；非空 = 编辑该上游 */
  editing: UpstreamEndpoint | null;
  /** 保存成功后的回调（新建时拿到新行——账号页用它直接切到新分组） */
  onSaved?: (item: UpstreamEndpoint) => void;
  /**
   * 「默认分组」那一行：新建时用它的地址 / 账号目录给表单带出建议值。
   * 只取两个字符串参与依赖，避免父组件每次刷新列表都把正在填的表单重置掉。
   */
  defaultUpstream?: UpstreamEndpoint | null;
  /**
   * 账号页的简洁模式：地址沿用默认分组，账号目录使用建议路径。
   */
  simple?: boolean;
}) {
  const t = useT();
  const id = useId();
  const [form, setForm] = useState<FormState>(emptyForm);
  const [single, setSingle] = useState(false);
  const [expiring, setExpiring] = useState(false);
  const [busy, setBusy] = useState(false);
  /** 账号目录是否被手动改过：没改过时跟随名称刷新建议路径 */
  const [dirTouched, setDirTouched] = useState(false);

  const defaultBaseUrl = defaultUpstream?.base_url || '';
  const defaultDir = defaultUpstream?.auth_dir || '';
  const local = isLocalDraft(editing, form, defaultBaseUrl, defaultDir);

  // 打开时按 editing / 默认分组重置。依赖只取字符串（见上面的注释）。
  useEffect(() => {
    if (!open) return;
    setSingle(editing?.local_group_pool === true && editing.local_single_account === true);
    setExpiring(editing?.local_group_pool === true && editing.local_expiring_first === true);
    if (editing) {
      setForm({
        name: editing.name,
        base_url: editing.base_url,
        api_key: '', // 不回填明文；留空 = 不修改
        note: editing.note || '',
        enabled: editing.enabled,
        // 还没配账号目录的分组：带出建议路径，用户直接保存即可开始用
        auth_dir: editing.auth_dir || suggestAuthDir(defaultDir, editing.name),
        container: editing.container || '',
      });
      setDirTouched(!!editing.auth_dir);
    } else {
      setForm({
        ...emptyForm,
        base_url: defaultBaseUrl,
        auth_dir: suggestAuthDir(defaultDir, ''),
      });
      setDirTouched(false);
    }
  }, [open, editing, defaultBaseUrl, defaultDir]);

  async function submit() {
    if (busy) return;
    // simple 模式下列表可能还没加载完（默认分组行未就绪）：地址兜底再校验，
    // 免得「只填了名称」却在保存时才报「地址不能为空」。
    const baseUrl = form.base_url.trim() || (simple ? defaultBaseUrl : '');
    if (!form.name.trim() || !baseUrl) {
      notify.err(t('upstreams.nameUrlRequired'));
      return;
    }
    const payload = {
      ...form, base_url: baseUrl,
      ...(local ? {local_single_account: single, local_expiring_first: expiring} : {}),
    };
    setBusy(true);
    try {
      const saved = editing
        ? await upstreamsApi.update(editing.id as number, payload)
        : await upstreamsApi.create(payload);
      if (local && saved.local_single_account !== single) {
        // 新建可能已落盘，回到列表核对，不保留可重复提交的弹窗。
        notify.warn(t('singleAccount.readbackFailed'));
      } else if (local && saved.local_expiring_first !== expiring) {
        notify.warn(t('creditPriority.readbackFailed'));
      } else {
        notify.ok(editing ? t('upstreams.updated') : t('upstreams.created'));
      }
      onOpenChange(false);
      onSaved?.(saved);
    } catch (e) {
      // 校验失败（目录不是绝对路径、容器名非法等）后端回 400 且给出原因——原样弹
      notify.err(errText(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-[440px]" showCloseButton>
        <DialogHeader>
          <DialogTitle>{editing ? t('upstreams.editTitle') : t('upstreams.addTitle')}</DialogTitle>
          {!simple && <DialogDescription>{t('upstreams.formGroupHint')}</DialogDescription>}
        </DialogHeader>
        {/* 布局类（space-y-4 / px-6）必须写在 Body **里面**这层：DialogBody 的
            className 落在 ScrollArea 的 Root 上，写在那儿字段之间会没有间距
            （见 DialogBody 的注释）。 */}
        <DialogBody className="max-h-[min(640px,calc(100dvh-12rem))]">
          <div className="space-y-4 px-6 pb-2">
            <div className="space-y-1.5">
              <Label htmlFor={id + '-name'} className="text-xs text-muted-foreground">{t('upstreams.fieldName')}</Label>
              <Input
                id={id + '-name'}
                value={form.name}
                onChange={(e) => {
                  const name = e.target.value;
                  setForm((f) => ({
                    ...f,
                    name,
                    // 名称变了、目录没被手动改过：建议路径跟着刷新
                    auth_dir: dirTouched ? f.auth_dir : suggestAuthDir(defaultDir, name),
                  }));
                }}
                placeholder={t('upstreams.fieldNamePlaceholder')}
                maxLength={64}
              />
            </div>
            {!simple && (
              <>
                <div className="space-y-1.5">
                  <Label htmlFor={id + '-base_url'} className="text-xs text-muted-foreground">{t('upstreams.fieldUrl')}</Label>
                  <Input
                    id={id + '-base_url'}
                    value={form.base_url}
                    onChange={(e) => setForm({...form, base_url: e.target.value})}
                    placeholder="http://127.0.0.1:7863"
                    maxLength={500}
                  />
                  <p className="text-xs leading-5 text-muted-foreground">
                    {t('upstreams.fieldUrlHint')}
                  </p>
                </div>
                <div className="space-y-1.5">
                  <Label htmlFor={id + '-api_key'} className="text-xs text-muted-foreground">{t('upstreams.fieldKey')}</Label>
                  <Input
                    id={id + '-api_key'}
                    value={form.api_key}
                    onChange={(e) => setForm({...form, api_key: e.target.value})}
                    // 编辑时不回填明文（接口只回脱敏值），当前值显示在占位里，「留空 = 不修改」
                    placeholder={editing && editing.has_key
                      ? t('upstreams.fieldKeyKeep', {masked: editing.api_key_masked})
                      : t('upstreams.fieldKeyPlaceholder')}
                    maxLength={500}
                  />
                </div>
                <div className="space-y-1.5">
                  <Label htmlFor={id + '-auth_dir'} className="text-xs text-muted-foreground">{t('upstreams.fieldDir')}</Label>
                  <Input
                    id={id + '-auth_dir'}
                    value={form.auth_dir}
                    onChange={(e) => {
                      setForm({...form, auth_dir: e.target.value});
                      setDirTouched(true);
                    }}
                    placeholder={t('upstreams.fieldDirPlaceholder')}
                    maxLength={500}
                  />
                  <p className="text-xs leading-5 text-muted-foreground">
                    {t('upstreams.fieldDirHint')}
                  </p>
                </div>
                <div className="space-y-1.5">
                  <Label htmlFor={id + '-container'} className="text-xs text-muted-foreground">{t('upstreams.fieldContainer')}</Label>
                  <Input
                    id={id + '-container'}
                    value={form.container}
                    onChange={(e) => setForm({...form, container: e.target.value})}
                    placeholder={t('upstreams.fieldContainerPlaceholder')}
                    maxLength={64}
                  />
                  <p className="text-xs leading-5 text-muted-foreground">
                    {t('upstreams.fieldContainerHint')}
                  </p>
                </div>
                <div className="space-y-1.5">
                  <Label htmlFor={id + '-note'} className="text-xs text-muted-foreground">{t('upstreams.fieldNote')}</Label>
                  <Textarea
                    id={id + '-note'}
                    value={form.note}
                    onChange={(e) => setForm({...form, note: e.target.value})}
                    maxLength={200}
                    rows={2}
                  />
                </div>
                <div className="flex items-center justify-between gap-3">
                  <Label htmlFor={id + '-enabled'} className="text-sm">{t('upstreams.fieldEnabled')}</Label>
                  <Switch
                    id={id + '-enabled'}
                    aria-label={t('upstreams.fieldEnabled')}
                    checked={form.enabled}
                    onCheckedChange={(v) => setForm({...form, enabled: v})}
                  />
                </div>
              </>
            )}
            {local && (
              <div className="space-y-1.5 border-t border-border/60 pt-4">
                <div className="flex items-center justify-between gap-3">
                  <Label htmlFor={id + '-single'} className="text-sm">{t('singleAccount.label')}</Label>
                  <Switch
                    id={id + '-single'}
                    aria-label={t('singleAccount.label')}
                    checked={single}
                    disabled={busy}
                    aria-describedby={id + '-single-hint'}
                    onCheckedChange={setSingle}
                  />
                </div>
                <div id={id + '-single-hint'} className="space-y-1 text-xs leading-5 text-muted-foreground">
                  <p>{t('singleAccount.groupScope')}</p>
                  {single && <p>{t('singleAccount.groupRecovery')}</p>}
                </div>
                <div className="flex items-center justify-between gap-3 pt-3">
                  <Label htmlFor={id + '-expiring'} className="text-sm">{t('creditPriority.label')}</Label>
                  <Switch
                    id={id + '-expiring'}
                    aria-label={t('creditPriority.label')}
                    aria-describedby={id + '-expiring-hint'}
                    checked={expiring}
                    disabled={busy}
                    onCheckedChange={setExpiring}
                  />
                </div>
                <p id={id + '-expiring-hint'} className="text-muted-foreground text-xs leading-5">
                  {t(single ? 'creditPriority.fixed' : 'creditPriority.groupScope')}
                </p>
              </div>
            )}
          </div>
        </DialogBody>
        <DialogFooter>
          <Button variant="outline" className="rounded-full" onClick={() => onOpenChange(false)}>
            {t('common.cancel')}
          </Button>
          <Button className="rounded-full" disabled={busy} onClick={submit}>
            {t('common.save')}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
