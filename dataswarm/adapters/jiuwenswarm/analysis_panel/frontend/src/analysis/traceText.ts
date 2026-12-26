/** The standalone plugin has no host translation instance. Only interpolate display labels. */
export function traceText(key: string, values: Record<string, unknown> = {}): string {
  return key.replace(/\{\{(\w+)\}\}/g, (_, name) => String(values[name] ?? '未记录'));
}
