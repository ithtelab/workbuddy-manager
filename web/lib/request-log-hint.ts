import type {RequestLog} from './types';

type Fields = Record<string, unknown>;

function object(value: unknown): value is Fields {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

function parseObject(raw: string): Fields | undefined {
  try {
    const value: unknown = JSON.parse(raw);
    return object(value) ? value : undefined;
  } catch {
    return undefined;
  }
}

/**
 * 旧日志可能是 Python 字典，或在第 500 个字符截断。只修复完整字段的前缀，
 * 保留原嵌套层级，防止把 metadata、请求 ID 或错误附文中的字段当成诊断。
 */
function logObject(raw: string): Fields | undefined {
  const parsed = parseObject(raw);
  if (parsed) return parsed;
  const token = /"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|[{}\[\]:,]|[^\s"'{}\[\]:,]+|\s+/y;
  let prefix = '';
  let closers = '';
  let complete = '';
  while (token.lastIndex < raw.length) {
    const start = token.lastIndex;
    const match = token.exec(raw);
    if (!match) {
      // #617 的旧网关将业务错误 JSON 放在 message 字符串里。它本身也可能被截断。
      const tail = raw.slice(start);
      if (prefix.endsWith('"message":') && tail.startsWith('"{')) {
        const message = tail.replace(/\\(?:u[\da-f]{0,3})?$/i, '');
        return parseObject(prefix + message + '"' + closers) ?? parseObject(complete);
      }
      break;
    }
    let part = match[0].trim();
    if (!part) continue;
    if (part.startsWith("'")) {
      part = '"' + part.slice(1, -1).replace(/\\.|"/g, s => s === "\\'" ? "'" : s === '"' ? '\\"' : s) + '"';
    } else if (part === 'True' || part === 'False') part = part.toLowerCase();
    else if (part === 'None') part = 'null';
    if (part === '{' || part === '[') closers = (part === '{' ? '}' : ']') + closers;
    if (part === '}' || part === ']') {
      if (part !== closers[0]) return undefined;
      closers = closers.slice(1);
    }
    // 只有分隔符前的值或完整字符串才是确定的，截断的数字不能补全为错误码或秒数。
    if (part === ',') complete = prefix + closers;
    if (prefix.endsWith(':') && part.startsWith('"')) complete = prefix + part + closers;
    prefix += part;
  }
  return parseObject(closers ? complete : prefix);
}

// 与后端 provider_rate 一致。14003 也可表示普通频控，不能只看数字或附加元数据。
const modelBusy = /^(?:model busy|this model is currently saturated|模型繁忙)(?:$|[.,;:!。，；：！])/i;
const otherError = /request illegal|account banned|账号访问受限|帳號訪問受限|insufficient credit|积分耗尽|积分不足/i;
const codeKeys = ['code', 'errCode', 'error_code'];
const reserveReasons = new Set([
  'schema', 'group_mismatch', 'identity', 'incomplete', 'amount', 'unverified', 'timeout', 'unavailable', 'stale',
  'insufficient', 'busy',
]);
const rejectionHints = new Map([
  ['channel_check_rejected', 'logs.hintChannel'],
  ['content_blocked', 'logs.hintContentBlocked'],
  ['request_rejected', 'logs.hintRejected'],
]);
const channelText = /渠道校[验驗]|通路驗證|\b(?:channel verification|official client|illegal api invocation from an unapproved channel)\b/i;
const rejectionText = /^(?:request blocked|request rejected|请求被拦截|请求已被拦截|请求被拒绝|請求被攔截|請求被拒絕)(?:$|[\s.,!?;:。，！？；：])/i;
const authCodes = new Set(['401', '12153', 'account_restricted', 'auth_rejected', 'unauthorized', 'invalid_token',
  'session_dead', 'invalid_grant', 'token_expired', 'expired_token', 'token_revoked']);
const authText = /offline user session not found|^\s*(?:code\s*[:=]\s*)?12153(?:\s|[:：]|$)|账[号户]访问受限|帳[號戶]訪問受限|account access (?:is )?restricted|[账帳][号號]因安全策略限制/i;

function codeText(value: unknown) {
  return typeof value === 'string' || typeof value === 'number' ? String(value).trim() : undefined;
}

function diagnosticCodes(node: Fields) {
  const codes = new Set<string>();
  for (const key of codeKeys) {
    if (!Object.hasOwn(node, key)) continue;
    codes.add(key === 'code' && node[key] === null ? '' : codeText(node[key]) ?? '?');
  }
  return Array.from(codes);
}

function conflictingError(body: Fields, source: Fields, allowed: string[]) {
  return body.success === true || source.success === true || Boolean(source.choices)
    || (source !== body && diagnosticCodes(body).some(code => !allowed.includes(code)));
}

// 认证冲突只用来排除渠道等推断，不从嵌套字段推断账号状态，也不复制其内容。
function hasAuthConflict(node: unknown): boolean {
  if (!object(node)) return false;
  if (node.externalRevocation === true || diagnosticCodes(node).some(code => authCodes.has(code.toLowerCase()))) return true;
  if (typeof node.error === 'string' && authCodes.has(node.error.trim().toLowerCase())) return true;
  for (const field of [node.msg, node.message, node.error_description, node.displayMsg, node.displayTips]) {
    for (const part of object(field) ? Object.values(field) : [field]) {
      if (typeof part !== 'string' || /^\s*(?:\{|\[)/.test(part)) continue;
      if (authText.test(part)) return true;
      if (/(?:\btoken\b|\bcredentials?\b|[ _-]token|令牌|凭证|憑證|token已)/i.test(part)
          && /(?:\brevoked\b|\bexpired\b|撤[销銷]|吊[销銷]|[过過]期)/i.test(part)) return true;
    }
  }
  return false;
}

// #629 的旧版 Responses 可能将业务 JSON 放在 code 为 null 的 error.message 中。
// 11128 由多类拒绝共用。只读同一错误节点中的说明，忽略请求回显和附加字段。
function rejectionCode(body: Fields, source: Fields): string | undefined {
  if (conflictingError(body, source, ['', '0', '200', '400', '403'])) return;
  if ([body, body.data, body.extError, source, source.data].some(hasAuthConflict)) return;
  let codes = diagnosticCodes(source);
  if (codes.length > 1) return;
  const wrapper = ['', '400', '403', '11128', '11-128'].includes(codes[0] ?? '')
    || (codes[0] === 'upstream_error' && body.http_status === 200);
  if (source !== body && wrapper && typeof source.message === 'string') {
    const message = source.message.trim().replace(/^status_code=(?:400|403),\s*/, '');
    if (message.startsWith('{')) {
      const nested = logObject(message);
      if (!nested || nested.success === true || nested.choices || hasAuthConflict(nested) || hasAuthConflict(nested.data)) return;
      source = nested;
      codes = diagnosticCodes(source);
    }
  }
  if (codes.length !== 1) return;
  if (rejectionHints.has(codes[0])) return codes[0];
  if (!['11128', '11-128'].includes(codes[0])) return;
  const details = [source.msg, source.message];
  for (const value of [source.displayMsg, source.displayTips]) {
    if (object(value)) details.push(value.en, value.zh, value['zh-CN'], value['zh-TW'], value['zh-hant']);
    else details.push(value);
  }
  const messages = details.flatMap(part => typeof part === 'string' && !/^\s*(?:\{|\[)/.test(part) ? [part.trim()] : []);
  if (messages.some(text => channelText.test(text))) return 'channel_check_rejected';
  if (messages.some(text => /blocked by security policy/i.test(text))) return 'content_blocked';
  // 明确的 HTTP 400/403 可确认请求被拒。旧日志里已开流的裸码不足以确认原因。
  if (body.http_status !== 200 || messages.some(text => rejectionText.test(text))) return 'request_rejected';
}

function rateConflict(body: Fields, source: Fields) {
  if (body !== source && 'code' in body && !['', '0', '200', '400', '429', '14003'].includes(codeText(body.code) ?? '?')) return true;
  return [body.data, body.extError, source.data].some(extra => object(extra)
    && codeKeys.some(k => k in extra && !['', '0', '200', '14003'].includes(codeText(extra[k]) ?? '?')));
}

function isModelBusy(source: Fields, code: string): boolean {
  let busy = source.reason === 'model_busy';
  for (const field of ['msg', 'message', 'displayMsg', 'displayTips']) {
    const value = source[field];
    for (const part of object(value) ? Object.values(value) : [value]) {
      if (typeof part !== 'string') continue;
      if (otherError.test(part)) return false;
      if (code === '14003' && modelBusy.test(part.trim())) busy = true;
    }
  }
  return busy;
}

function retrySeconds(source: Fields): number | undefined {
  const policy = object(source.retry_policy) ? source.retry_policy : {};
  for (const value of [source.retry_after, policy.retry_after]) {
    if (typeof value !== 'number' && !(typeof value === 'string' && /^\d{1,15}$/.test(value.trim()))) continue;
    const seconds = Number(value);
    if (Number.isInteger(seconds) && seconds > 0 && seconds <= 86400) return seconds;
  }
}

function errorSignals(status: number, error: string) {
  const codes = new Set<string>();
  let reason = '';
  let message = error.slice(0, 500).trim().replace(/^status_code=(?:400|403),\s*(?=\{)/, '');
  let reserveSource: 'panel' | 'gateway' | undefined;
  let reserveReason: string | undefined;
  let retryAfter: number | undefined;
  let openingStatus: number | undefined;
  let busy = false;
  for (let depth = 0; depth < 2 && message.startsWith('{'); depth++) {
    const body = logObject(message);
    message = '';
    if (!body || body.choices) break;
    const value = object(body.error) ? body.error : body;
    const rejection = depth === 0 && (status === 400 || status === 403 || (status === 502 && body.http_status === 200))
      ? rejectionCode(body, value) : undefined;
    if (rejection) {
      codes.add(rejection);
      if (body.http_status === 200 && value !== body) openingStatus = 200;
      break;
    }
    const observed = codeKeys.filter(k => k in value).map(k => codeText(value[k]));
    const code = observed[0] ?? '';
    if (rejectionHints.has(code) || observed.some(x => x !== code)) break;
    if (code === 'credit_reserve' && (depth !== 0 || conflictingError(body, value, ['', '0', '200', '503']))) break;
    if (['429', 'rate_limit_exceeded', '14003', ''].includes(code) && rateConflict(body, value)) break;
    if (code) codes.add(code);
    // 面板已开流后才收到失败帧时，外层记录开流状态。嵌套错误和附文不能提供它。
    if (depth === 0 && body.http_status === 200 && value !== body &&
        (publicCodes.has(code) || code === 'upstream_error')) openingStatus = 200;
    if (code === 'credit_reserve') {
      // 面板只会成对记录这两个字段。旧日志和残缺记录不能据此推断拦截位置。
      const {reserve_source: source, reserve_reason: reason} = value;
      if (status === 503 && value !== body && value.code === code && (source === 'panel' || source === 'gateway')
          && typeof reason === 'string' && reserveReasons.has(reason)) {
        reserveSource = source;
        reserveReason = reason;
      }
      break;
    }
    if (body.error === 'invalid_grant') codes.add('invalid_grant');
    if (code === 'no_healthy_account' && typeof value.reason === 'string') reason = value.reason;
    if (code === 'rate_limit_exceeded' && (value.reason === 'cooling' || value.reason === 'model_cooling')) {
      reason = value.reason;
    }
    if (code === 'rate_limit_exceeded' || code === '14003') busy = isModelBusy(value, code);
    // 网关合并 Retry-After 后的值优先，旧 message 里的 retry_policy 只作回退。
    retryAfter ??= retrySeconds(value);
    const next = typeof body.error === 'string' ? body.error : value.message ?? value.msg;
    // 只解析网关错误的直接 message，明确的账号异常不能被其附文覆盖。
    if (busy || (reason && reason !== 'unavailable')) break;
    message = typeof next === 'string' ? next.trim() : '';
    if (message.startsWith('{') && (body === value || !['', '429', 'rate_limit_exceeded', 'no_healthy_account'].includes(code))) {
      message = '';
    }
  }
  const explicit = /(?:^|最后原因[：:])\s*(?:code\s*[:=]\s*(\d+)(?=\s|[:："']|$)|(\d+)(?=[:："'）]|$))/i.exec(message);
  if (explicit) codes.add(explicit[1] || explicit[2]);
  return {codes, message, reason, busy, retryAfter, openingStatus, reserveSource, reserveReason};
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

function hintFor(status: number, signals: ReturnType<typeof errorSignals>): string | null {
  if (status < 400) return null;
  const {codes, message, reason, busy} = signals;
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
  for (const [code, hint] of rejectionHints) if (codes.has(code)) return hint;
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
  if (status === 429 || status === 503) {
    if (busy) return 'logs.hintModelBusy';
    if (codes.has('14003')) return 'logs.hintUpstreamRate';
  }
  if (status === 429) {
    if (reason === 'cooling' || reason === 'model_cooling') return poolHint(reason);
    if (codes.has('6020') || codes.has('upstream_queue')) return 'logs.hintQueue';
    if (/^网关总请求过于频繁/.test(message)) return 'logs.hintRateGateway';
    if (/^(?:该密钥请求过于频繁|密钥(?:配额|今日 token 额度|积分额度)已用尽)/.test(message)) return 'logs.hintRate';
    return 'logs.hintRateUnknown';
  }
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

export function requestLogHint(status: number, error: string | null): string | null {
  return hintFor(status, errorSignals(status, error ?? ''));
}

// 只复制约定的协议字段。尤其不能拷贝错误原文、模型别名、用户标识和请求上下文。
const publicCodes = new Set([
  'invalid_api_key', 'invalid_token', 'invalid_grant', 'account_restricted', 'account_changed',
  'auth_gateway_unavailable', 'auth_realm_unavailable', 'refresh_busy', 'refresh_unavailable',
  'token_revoked', 'token_expired', 'session_dead', 'auth_rejected', 'credit_reserve', ...rejectionHints.keys(),
  'upstream_unavailable', 'model_not_found', 'rate_limit_exceeded', 'no_healthy_account', 'upstream_queue',
  '6004', '6020', '11101', '11102', '11133', '11140', '11148', '12153', '14003', '14018',
]);

export function requestLogDiagnosis(row: RequestLog) {
  const signals = errorSignals(row.status, row.error ?? '');
  const hint = hintFor(row.status, signals);
  const codes = Array.from(signals.codes).filter(code => publicCodes.has(code));
  const reason = hint === 'logs.hintModelBusy' ? 'model_busy'
    : signals.reason === 'unavailable' || poolHint(signals.reason) !== 'logs.hintPool' ? signals.reason : undefined;
  const retryable = hint === 'logs.hintQueue'
    || codes.some(code => ['rate_limit_exceeded', '6004', '14003', 'refresh_busy'].includes(code))
    || ['cooling', 'busy', 'model_cooling'].includes(reason ?? '');
  const retryAfter = retryable && (row.status === 429 || row.status === 503) ? signals.retryAfter : undefined;
  const account = row.account ? 'recorded' : row.account_expected === false ? 'not_expected'
    : row.account_expected === true ? 'pending' : 'unknown';
  const status = Number.isInteger(row.status) && row.status >= 100 && row.status <= 599 ? row.status : undefined;
  const openingStatus = row.stream === true && status && status >= 400 ? signals.openingStatus : undefined;
  const summary = JSON.stringify({
    utc: Number.isFinite(row.ts) && row.ts > 0 && row.ts <= 253402300799
      ? new Date(row.ts * 1000).toISOString() : undefined,
    realm: row.realm === 'cn' || row.realm === 'global' ? row.realm : undefined,
    http: openingStatus ?? status,
    terminal_status: openingStatus ? status : undefined,
    latency_ms: Number.isSafeInteger(row.latency_ms) && row.latency_ms >= 0 ? row.latency_ms : undefined,
    stream: typeof row.stream === 'boolean' ? row.stream : undefined,
    account,
    codes: codes.length ? codes : undefined,
    reserve_source: signals.reserveSource,
    reserve_reason: signals.reserveReason,
    reason,
    retry_after: retryAfter,
  }, null, 2);
  return {
    hint, retryAfter, openingStatus, summary,
    reserveSource: hint === 'logs.hintReserve' ? signals.reserveSource ?? 'unknown' : undefined,
    reserveReason: signals.reserveReason,
  };
}
