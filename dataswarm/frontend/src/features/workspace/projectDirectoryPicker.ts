export type ProjectDirectoryPickResult =
  | { ok: true; path: string; name: string }
  | { ok: false; reason: 'unsupported' | 'cancelled' | 'failed'; message?: string };

export type ProjectFilePickResult =
  | { ok: true; path: string; name: string }
  | { ok: false; reason: 'unsupported' | 'cancelled' | 'failed'; message?: string };

export interface SelectProjectFileOptions {
  initialPath?: string;
  title?: string;
  extensions?: string[];
}

export function isLikelyAbsolutePath(path: string): boolean {
  const trimmed = path.trim();
  return trimmed.startsWith('/') || /^[A-Za-z]:[\\/]/.test(trimmed) || /^\\\\[^\\]+\\[^\\]+/.test(trimmed);
}

function getDirectoryName(path: string): string {
  const normalized = path.trim().replace(/[\\/]+$/, '');
  const parts = normalized.split(/[\\/]+/).filter(Boolean);
  return parts[parts.length - 1] || normalized;
}

function normalize(selectedPath: string | null | undefined): { ok: true; path: string; name: string } | { ok: false; reason: 'cancelled' } {
  if (!selectedPath || !selectedPath.trim()) return { ok: false, reason: 'cancelled' };
  const path = selectedPath.trim();
  return { ok: true, path, name: getDirectoryName(path) };
}

function pickViaHost(kind: 'file' | 'directory', options: SelectProjectFileOptions): Promise<ProjectFilePickResult> {
  const unavailable = { ok: false, reason: 'unsupported' } as const;
  if (typeof window === 'undefined' || window.parent === window || typeof MessageChannel === 'undefined') {
    return Promise.resolve(unavailable);
  }
  const origin = new URLSearchParams(window.location.search).get('picker_origin');
  if (!origin || !/^https?:\/\/(?:localhost|127\.0\.0\.1|\[::1\])(?::\d+)?$/.test(origin)) {
    return Promise.resolve(unavailable);
  }
  return new Promise((resolve) => {
    const { port1, port2 } = new MessageChannel();
    const finish = (result: ProjectFilePickResult) => {
      clearTimeout(timer);
      port1.close();
      resolve(result);
    };
    // A missing host should fail quickly. Allow time for the user once the dialog opens.
    let timer = setTimeout(() => finish(unavailable), 3000);
    port1.onmessage = ({ data }) => {
      if (data?.pending) {
        clearTimeout(timer);
        timer = setTimeout(() => finish(unavailable), 10 * 60 * 1000);
      } else if (data?.ok && typeof data.path === 'string' && isLikelyAbsolutePath(data.path)) {
        finish(normalize(data.path));
      } else if (data?.reason === 'cancelled' || data?.reason === 'failed') {
        finish({ ok: false, reason: data.reason });
      } else {
        finish(unavailable);
      }
    };
    try {
      window.parent.postMessage({ type: 'dataswarm.pick-path', kind, ...options }, origin, [port2]);
    } catch {
      finish(unavailable);
    }
  });
}

export async function selectProjectDirectory(options?: { initialDir?: string }): Promise<ProjectDirectoryPickResult> {
  const pick = typeof window !== 'undefined' ? window.pywebview?.api?.select_project_directory : undefined;
  if (typeof pick !== 'function') return pickViaHost('directory', { initialPath: options?.initialDir });
  try {
    return normalize(await pick());
  } catch (error) {
    return { ok: false, reason: 'failed', message: error instanceof Error ? error.message : String(error) };
  }
}

export async function selectProjectFile(options: SelectProjectFileOptions = {}): Promise<ProjectFilePickResult> {
  const pick = typeof window !== 'undefined' ? window.pywebview?.api?.select_local_file_path : undefined;
  if (typeof pick !== 'function') return pickViaHost('file', options);
  try {
    const selected = options.extensions
      ? await pick(options.initialPath ?? null, options.title ?? null, options.extensions)
      : await pick(options.initialPath ?? null, options.title ?? null);
    return normalize(selected);
  } catch (error) {
    return { ok: false, reason: 'failed', message: error instanceof Error ? error.message : String(error) };
  }
}
