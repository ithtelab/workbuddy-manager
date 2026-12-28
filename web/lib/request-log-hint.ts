/**
 * 只返回本地翻译键。日志里可能有截断的 JSON、旧版 Python 字典文本和
 * message 中嵌套的业务错误。不要把 requestId、模型名或累计用量当成业务码。
 */
function errorSignals(error: string) {
  const codes = new Set<string>();
  let reason = '';
  let message = error.slice(0, 500).trim();
  for (let depth = 0; depth < 2 && message.startsWith('{'); depth++) {
    try {
      const body = JSON.parse(message);
      // 搜索协议把 error 写成文本，code / reason 在同一级；聊天协议则嵌套一层。
      const value = body?.error && typeof body.error === 'object' ? body.error : body;
      if (typeof value?.code === 'string' || typeof value?.code === 'number') {
        codes.add(String(value.code));
      }
      if (!reason && typeof value?.reason === 'string') reason = value.reason;
      if (body?.error === 'invalid_grant') codes.add('invalid_grant');
      const next = typeof body?.error === 'string' ? body.error : value?.message ?? value?.msg;
      message = typeof next === 'string' ? next.trim() : '';
    } catch {
      // 历史记录或截断的封套仍可保留完整的 code 字段。
      message = message.replace(/\\(["'])/g, '$1');
      for (const match of message.matchAll(/["']code["']\s*:\s*["']?([\w-]+)(?=["'\s,}]|$)/g)) {
        codes.add(match[1]);
      }
      reason ||= /["']reason["']\s*:\s*["']([a-z_]+)["']/.exec(message)?.[1] ?? '';
      break;
    }
  }
  const explicit = /(?:^|最后原因[：:]|["']message["']\s*:\s*["'])\s*(?:code\s*[:=]\s*(\d+)(?=\s|[:："']|$)|(\d+)(?=[:："'）]|$))/i.exec(message);
  if (explicit) codes.add(explicit[1] || explicit[2]);
  return {codes, message, reason};
}

/** 只认上游公布的诊断类别。未识别的原因回到普通池提示。 */
function poolHint(reason: string) {
  switch (reason) {
    case 'cooling': return 'logs.hintCooling';
    case 'model_cooling': return 'logs.hintModelRate';
    case 'model_missing': return 'logs.hintModel';
    case 'credit_exhausted': return 'logs.hintCredits';
    case 'reauth': return 'logs.hintSession';
    case 'paused': return 'logs.hintPaused';
    case 'restricted': return 'logs.hintRestricted';
    case 'busy': return 'logs.hintBusy';
    case 'empty': return 'logs.hintEmpty';
    case 'disabled': return 'logs.hintDisabled';
    case 'upstream_unreachable': return 'logs.hintConnection';
    default: return 'logs.hintPool';
  }
}

export function requestLogHint(status: number, error: string | null): string | null {
  if (status < 400) return null;
  const {codes, message, reason} = errorSignals(error ?? '');
  if (codes.has('invalid_api_key')) return 'logs.hintAuth';
  if (codes.has('account_restricted')) return 'logs.hintRestricted';
  if (codes.has('account_changed')) return 'logs.hintAccountChanged';
  if (codes.has('auth_gateway_unavailable')) return 'logs.hintAuthGateway';
  if (codes.has('auth_realm_unavailable')) return 'logs.hintAuthRealm';
  if (codes.has('refresh_busy')) return 'logs.hintRefreshBusy';
  if (codes.has('refresh_unavailable')) return 'logs.hintRefreshUnavailable';
  if (codes.has('token_revoked')) return 'logs.hintRevoked';
  if (codes.has('token_expired')) return 'logs.hintExpired';
  if (codes.has('credit_reserve') || /^积分保留保护已拦截/.test(message)) return 'logs.hintReserve';
  if (codes.has('11101') || codes.has('11133') || codes.has('11148')) return 'logs.hintRequest';
  if (codes.has('14018')) return 'logs.hintCredits';
  if (codes.has('6004') || (codes.has('11140') && /model provider is rate[- ]limiting/i.test(message))) {
    return 'logs.hintModelRate';
  }
  if (codes.has('11140')) return 'logs.hintRestriction';
  if (codes.has('12153') || codes.has('session_dead') || codes.has('invalid_grant') || codes.has('auth_rejected')
      || /令牌已过期且自动续期失败/.test(message)
      || /^(?:12153 session dead|401 auth rejected|Account authorization failed\. Check the account login in the manager\.)/i.test(message)) {
    return 'logs.hintSession';
  }
  if (status === 401) return 'logs.hintAuth';
  if (status === 429) return 'logs.hintRate';
  if (status !== 403 && (codes.has('11102') || codes.has('model_not_found') || /service info not found/i.test(message))) {
    return 'logs.hintModel';
  }
  if (status !== 502 && status !== 503) return null;

  if (/密钥绑定的上游/.test(message)) return 'logs.hintBinding';
  if (codes.has('upstream_unavailable') || /上游(?:不可用|连接失败|响应读取失败)|connect(?:ion)? (?:failed|refused)|all connection attempts failed/i.test(message)) {
    return 'logs.hintConnection';
  }
  if (codes.has('no_healthy_account') || /no[_ ]healthy[_ ]account|分组内(?:当前)?没有可用|分组账号已保护性暂停/i.test(message)) {
    return poolHint(reason);
  }
  return status === 503 ? 'logs.hintUnavailable' : null;
}
