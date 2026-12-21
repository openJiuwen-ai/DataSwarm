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

export async function selectProjectDirectory(_options?: { initialDir?: string }): Promise<ProjectDirectoryPickResult> {
  const pick = typeof window !== 'undefined' ? window.pywebview?.api?.select_project_directory : undefined;
  if (typeof pick !== 'function') return { ok: false, reason: 'unsupported', message: '当前环境不支持目录选择，请手动输入路径' };
  try {
    return normalize(await pick());
  } catch (error) {
    return { ok: false, reason: 'failed', message: error instanceof Error ? error.message : String(error) };
  }
}

export async function selectProjectFile(options: SelectProjectFileOptions = {}): Promise<ProjectFilePickResult> {
  const pick = typeof window !== 'undefined' ? window.pywebview?.api?.select_local_file_path : undefined;
  if (typeof pick !== 'function') return { ok: false, reason: 'unsupported', message: '当前环境不支持文件选择，请手动输入路径' };
  try {
    const selected = options.extensions
      ? await pick(options.initialPath ?? null, options.title ?? null, options.extensions)
      : await pick(options.initialPath ?? null, options.title ?? null);
    return normalize(selected);
  } catch (error) {
    return { ok: false, reason: 'failed', message: error instanceof Error ? error.message : String(error) };
  }
}
