/**
 * 数据域接口的地址。
 *
 * 数据域的接口（`/api/dataagent/`、`/api/inspection/`）由数据知识引擎提供，页面直接请求引擎，
 * 生产构建由知识引擎同源托管。单独运行 Vite 时默认连接本机 30003。
 */
const DEFAULT_DATA_ENGINE_PORT = 30003;
const DATA_API_PREFIXES = ['/api/dataagent/', '/api/inspection/'];

interface PageOrigin {
  origin: string;
  protocol: string;
  hostname: string;
}

/** 数据知识引擎的地址；可以用构建变量 VITE_DATASWARM_ENGINE_URL 指定其他地址。 */
export function getDataEngineBase(pageOrigin: PageOrigin = window.location): string {
  const configured = (import.meta.env?.VITE_DATASWARM_ENGINE_URL as string | undefined)?.trim();
  if (configured) return configured.replace(/\/+$/, '');
  return import.meta.env?.DEV
    ? `${pageOrigin.protocol}//${pageOrigin.hostname}:${DEFAULT_DATA_ENGINE_PORT}`
    : pageOrigin.origin;
}

/** 把数据域接口的相对地址指向知识引擎；已经是完整地址，或者不属于数据域的地址，原样返回。 */
export function toDataApiUrl(url: string, pageOrigin?: PageOrigin): string {
  if (/^[a-z][a-z0-9+.-]*:\/\//i.test(url)) return url;
  if (!DATA_API_PREFIXES.some((prefix) => url.startsWith(prefix))) return url;
  return `${getDataEngineBase(pageOrigin)}${url}`;
}
