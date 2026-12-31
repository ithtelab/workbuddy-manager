/**
 * ChatProxySwitch 的纯展示状态推导（Node 可单测）。
 *
 * 保存后若运行期尚未追上配置（热重载窗口 / 容器重启），后端返回旧的
 * chat_uses_socks 与新的 config_inference_direct + pending_reload。此时开关必须
 * 渲染“已保存的目标值”，否则用户会看到开关弹回旧值、再点一次又把配置改回去。
 */
export interface ChatProxyDisplayInput {
  available?: boolean;
  error?: string;
  inference_direct: boolean | null;
  chat_uses_socks: boolean | null;
  effective_source?: 'upstream' | 'config' | null;
  config_inference_direct?: boolean | null;
  pending_reload?: boolean;
}

export interface ChatProxyDisplay {
  /** 开关当前应显示的布尔值（true = 聊天走 SOCKS5） */
  checked: boolean;
  /** 用于状态文案/下次点击语义的当前值；加载中为 null */
  usesSocks: boolean | null;
  /** 已保存目标与运行期不一致，正在等待生效 */
  pending: boolean;
  /** 是否显示“被环境变量覆盖”提示 */
  showEnvOverride: boolean;
}

export function chatProxyDisplay(state: ChatProxyDisplayInput | null): ChatProxyDisplay {
  if (!state) {
    return {checked: false, usesSocks: null, pending: false, showEnvOverride: false};
  }
  const pending = state.pending_reload === true;
  const configTarget = typeof state.config_inference_direct === 'boolean'
    ? !state.config_inference_direct
    : null;
  const usesSocks = pending && configTarget !== null ? configTarget : state.chat_uses_socks;
  const showEnvOverride = state.effective_source === 'upstream'
    && !pending
    && typeof state.config_inference_direct === 'boolean'
    && typeof state.inference_direct === 'boolean'
    && state.config_inference_direct !== state.inference_direct;
  return {
    checked: usesSocks === true,
    usesSocks,
    pending,
    showEnvOverride,
  };
}

/** 保存成功后是否需要轮询 /api/settings/chat-proxy 等待运行期追上配置。 */
export function shouldPollChatProxy(state: ChatProxyDisplayInput | null): boolean {
  return Boolean(state && state.available !== false && state.pending_reload === true);
}
