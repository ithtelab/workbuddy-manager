/**
 * 只返回本地翻译键。日志里可能有截断的 JSON、旧版 Python 字典文本和
 * message 中嵌套的业务错误。不要把 requestId、模型名或累计用量当成业务码。
 */
function errorSignals(error: string): {codes: Set<string>; message: string} {
  const codes = new Set<string>();
  let message = error.slice(0, 500).trim();
  for (let depth = 0; depth < 2 && message.startsWith('{'); depth++) {
    try {
      const body = JSON.parse(message);
      const value = body?.error ?? body;
      if (typeof value?.code === 'string' || typeof value?.code === 'number') {
        codes.add(String(value.code));
      }
      const next = typeof value === 'string' ? value : value?.message ?? value?.msg;
      message = typeof next === 'string' ? next.trim() : '';
    } catch {
      // 历史记录或截断的封套仍可保留完整的 code 字段。
      message = message.replace(/\\(["'])/g, '$1');
      for (const match of message.matchAll(/["']code["']\s*:\s*["']?([\w-]+)(?=["'\s,}]|$)/g)) {
        codes.add(match[1]);
      }
      break;
    }
  }
  const explicit = /(?:^|最后原因[：:]|["']message["']\s*:\s*["'])\s*(?:code\s*[:=]\s*(\d+)(?=\s|[:："']|$)|(\d+)(?=[:："'）]|$))/i.exec(message);
  if (explicit) codes.add(explicit[1] || explicit[2]);
  return {codes, message};
}

export function requestLogHint(status: number, error: string | null): string | null {
  if (status < 400) return null;
  const {codes, message} = errorSignals(error ?? '');
  if (codes.has('11101') || codes.has('11133') || codes.has('11148')) return 'logs.hintRequest';
  if (codes.has('11102') || codes.has('model_not_found') || /service info not found/i.test(message)) {
    return 'logs.hintModel';
  }
  if (codes.has('14018')) return 'logs.hintCredits';
  if (codes.has('6004')) return 'logs.hintModelRate';
  if (codes.has('11140')) return 'logs.hintRestriction';
  if (codes.has('12153') || codes.has('session_dead') || codes.has('invalid_grant')
      || /令牌已过期且自动续期失败/.test(message)) return 'logs.hintSession';
  if (status === 401 || codes.has('invalid_api_key')) return 'logs.hintAuth';
  if (status === 429) return 'logs.hintRate';
  if (status !== 502 && status !== 503) return null;

  if (/密钥绑定的上游/.test(message)) return 'logs.hintBinding';
  if (codes.has('upstream_unavailable') || /上游(?:不可用|连接失败|响应读取失败)|connect(?:ion)? (?:failed|refused)|all connection attempts failed/i.test(message)) {
    return 'logs.hintConnection';
  }
  if (codes.has('no_healthy_account') || /no[_ ]healthy[_ ]account|分组内(?:当前)?没有可用|分组账号已保护性暂停/i.test(message)) {
    return 'logs.hintPool';
  }
  return status === 503 ? 'logs.hintUnavailable' : null;
}
