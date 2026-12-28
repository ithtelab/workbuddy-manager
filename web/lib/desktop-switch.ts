import type {accountApi} from './api';

type Status = Awaited<ReturnType<typeof accountApi.desktopStatus>>;

/** 未配置、请求失败及只读场景均隐藏。旧版服务仅在明确就绪时保留原操作。 */
export function desktopSwitchState(isAdmin: boolean, status: Status | null, product?: 'cn' | 'global') {
  if (!isAdmin || !status?.ok || status.configured === false) return null;
  const selected = product ? status.products?.[product] : undefined;
  if (selected?.mounted === false) return null;
  const mounted = selected?.mounted ?? status.mounted;
  if (mounted && (selected?.writable ?? status.writable)) return {ready: true} as const;
  if (!status.configured) return null;
  if (selected?.invalid || (!product && Object.values(status.products ?? {}).some((p) => p.invalid))) {
    return {ready: false, reason: 'accounts.desktopInvalidSession', setup: null} as const;
  }

  const setup = status.deployment === 'docker' ? 'accounts.desktopSetupDocker'
    : status.deployment === 'windows' ? 'accounts.desktopSetupWindows'
    : 'accounts.desktopSetupNative';
  const reason = mounted ? 'accounts.desktopNotWritable' : 'accounts.desktopNotMounted';
  return {ready: false, setup, reason} as const;
}
