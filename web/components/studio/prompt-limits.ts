/** 与提示词优化接口的请求上限对齐，防止异常模型回执把无界文本塞进输入框。 */
export const MAX_OPTIMIZED_PROMPT_LENGTH = 4000;

export function capOptimizedPrompt(value: unknown): string {
  return typeof value === 'string' ? value.trim().slice(0, MAX_OPTIMIZED_PROMPT_LENGTH) : '';
}
