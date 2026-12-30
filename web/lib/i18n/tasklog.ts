/**
 * 「任务记录 → 结果列」的本地化（多语言补漏）。
 *
 * 这一列展示的是**服务端落库的结果文案**（`server/services/tasklog.py`、
 * `taskrun.py`、`accounts.py`、`tencent.py`），库里存的一直是中文原文 ——
 * 原文要留着跟上游日志对照，所以本地化只发生在**展示层**：这里按模板反解，
 * 命中就把固定措辞换成当前语言，数字、账号、异常文本这类**数据**原样保留。
 *
 * 三点与前两处（`taskrun.ts` / `tasks/page.tsx`）保持一致：
 *   · 只匹配**完整一行**（^…$）：结果文本里可能混着自由文本，宽松匹配有把
 *     行内普通内容当模板吞掉的风险；
 *   · 未命中返回 null，由调用方退到短语表兜底 —— 新文案最坏是继续显示中文
 *     原文，不会出现空行、键名或丢内容；
 *   · 简体中文下保留原文。已拆分的签到和余额失败单独显示，原始合计保留在提示中。
 */
import {t as tStatic, tp as tpStatic} from './index';

/** 结果行规则：命中即按当前语言重排，未命中返回 null。 */
type ResultRule = [RegExp, (m: RegExpMatchArray) => string];

/**
 * 「阶段名: 详情」的失败行（`server/services/tasklog.py` 的 `_STAGE_LABELS`）。
 * 阶段名与详情都各有一条短语表译文，这里只负责按当前语言的标点把两半拼回去。
 */
const STAGE_LABELS =
  '刷新令牌失败|获取 Buddy 信息失败|签署协议失败|领养失败|派出失败|查询旅行状态失败|领奖失败|保存令牌失败';

// 保持上游状态码原样，便于按任务记录排查。读取失败和写入结果未确认的提示不同。
const TRAVEL_CODES = /((?: · HTTP [1-5]\d{2})?(?: · code=\d{1,8}(?:-\d{1,4})?)?)/.source;
const travelFields = (m: RegExpMatchArray) => ({stage: tpStatic(m[1]), reason: tpStatic(m[2]), codes: m[3]});

// 旧网关的 fail 还包括余额查询失败。只要有明确的 fail_checkin，就用它显示签到失败数。
// 余额查询是独立操作，既不能冲掉已确认的签到，也不能套用签到成功的颜色。
const CHECKIN_SUMMARY =
  /^本轮签到完成：共 (\d+|\?) 个，成功 (\d+)，已签到 (\d+)，失败 (\d+)，跳过 (\d+)(?:（(?:签到失败 (\d+)(?:，余额查询失败 (\d+))?|余额查询失败 (\d+))）)?$/;

export function checkinSummary(message?: string) {
  const match = CHECKIN_SUMMARY.exec(message?.trim() || '');
  if (!match) return null;
  const [, total, ok, already, fail, skipped, checkin, resourceWithCheckin, resourceOnly] = match;
  const resource = resourceWithCheckin ?? resourceOnly;
  const counts = {total, ok, already, fail: checkin ?? fail, skipped};
  return {
    text: checkin === undefined
      ? tStatic('tasks.runCheckinSummary', counts)
      : tStatic('tasks.runCheckinBreakdown', counts),
    balance: resource === undefined ? '' : tStatic('tasks.balanceQueryFailures', {n: resource}),
    balanceFailed: Number(resource) > 0,
  };
}

const RULES: ResultRule[] = [
  // ── 脚本类任务（开学季 / 夜猫）：`执行成功（<脚本>）` / `执行失败（<详情>）` ──
  [/^执行成功（([\s\S]+)）$/, (m) => tStatic('tasks.runResultOk', {script: m[1]})],
  [/^执行失败（([\s\S]+)）$/, (m) => tStatic('tasks.runResultFail', {msg: m[1]})],

  // 保留旧版领养奖励的历史记录及其实际积分数。
  [/^领养成功：获得 (\d+) 积分$/, (m) => tStatic('tasks.travelAdoptionReward', {n: m[1]})],

  [/^已派出旅行（目的地 (\d+)）$/, (m) => tStatic('tasks.travelDeparted', {location: m[1]})],
  [/^跳过：旅行进行中（行程 (\d+)）$/, (m) => tStatic('tasks.travelInProgress', {record: m[1]})],
  [/^行程 (\d+) 领奖成功，获得 (\d+) 积分$/, (m) => tStatic('tasks.travelReward', {record: m[1], credits: m[2]})],
  [
    new RegExp(`^(猫咪档案|行程状态|旅行配置) · ([^·]+)，已跳过${TRAVEL_CODES}$`),
    (m) => tStatic('tasks.travelCheckSkipped', travelFields(m)),
  ],
  [
    new RegExp(`^(派出结果|领奖结果)未确认 · ([^·]+)。请先核对，避免重复操作${TRAVEL_CODES}$`),
    (m) => tStatic('tasks.travelResultUnknown', travelFields(m)),
  ],

  // ── 计划阶段跳过：理由来自上游，是数据，原样保留 ──────────────────
  [/^计划任务未执行[:：]\s*([\s\S]+)$/, (m) => tStatic('tasks.runScheduledSkip', {reason: m[1]})],

  // ── 签到失败明细（`accounts.py` / `tencent.py`）────────────────────
  // 保留明确拒绝的上游错误类型与状态码，和暂时无法确认的回执分开展示。
  [/^(未能确认签到活动，已跳过签到)[:：]\s*(upstream [\w-]+ \(http \d{3}\)[:：]\s*)?(.+)$/, (m) =>
    tStatic('tasks.stageLine', {label: tpStatic(m[1]), detail: (m[2] || '') + tpStatic(m[3])})],
  [/^(upstream [\w-]+ \(http \d{3}\)[:：]\s*)(上游拒绝了签到请求)$/, (m) => m[1] + tpStatic(m[2])],
  // 异常文本是英文技术信息，原样保留，只把固定前缀换掉。
  [/^签到返回 code=(\S+)$/, (m) => tStatic('tasks.checkinCodeReturn', {code: m[1]})],
  [/^签到异常[:：]\s*([\s\S]+)$/, (m) => tStatic('tasks.checkinException', {exc: m[1]})],
  [/^读取失败[:：]\s*([\s\S]+)$/, (m) => tStatic('tasks.checkinReadFailed', {exc: m[1]})],

  // ── 「阶段名: 详情」的失败行（刷新令牌 / 领养 / 派出 …）────────────
  [
    new RegExp(`^(${STAGE_LABELS})[:：]\\s*([\\s\\S]+)$`),
    (m) => tStatic('tasks.stageLine', {label: tpStatic(m[1]), detail: tpStatic(m[2])}),
  ],
];

/**
 * 结果文案本地化：是已知模板就返回译文，否则返回 null（调用方退到短语表）。
 */
export function translateTaskLogText(message: string): string | null {
  const body = (message || '').trim();
  if (!body) return null;
  const summary = checkinSummary(body);
  if (summary) return [summary.text, summary.balance].filter(Boolean).join(' · ');
  for (const [pattern, build] of RULES) {
    const hit = pattern.exec(body);
    if (hit) return build(hit);
  }
  return null;
}

/**
 * 「一键执行」历史里的**结果摘要**（`server/services/taskrun.py` 的 `_summarize`）。
 *
 * 摘要会被拼进「一键做任务（ALL）{摘要}」的外层模板里，所以必须在拼接前先重排，
 * 否则整行已经带上了译文标签，外层模板就再也匹配不上了。没有模板可用
 * （脚本自己打出来的 `task_runner done: …`）时退回短语表，仍是原样。
 */
export function translateRunSummary(summary: string): string {
  const body = (summary || '').trim();
  const m = /^退出码 (\S+)$/.exec(body);
  if (m) return tStatic('tasks.runExitCode', {code: m[1]});
  const f = /^失败[:：]\s*([\s\S]+)$/.exec(body);
  if (f) return tStatic('tasks.runFailed', {msg: f[1]});
  // `完成` / `超时终止` 是固定文案，走短语表
  return tpStatic(body);
}
