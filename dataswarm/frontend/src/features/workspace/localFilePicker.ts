export const DESKTOP_LOCAL_FILES_EVENT = 'jiuwen-desktop-local-files';
export const DESKTOP_FILE_DRAG_EVENT = 'jiuwen-desktop-file-drag';

export type DesktopLocalFilesEventDetail = {
  source?: 'drop' | 'paste' | string;
  files?: unknown;
  directories?: unknown;
  clientX?: number;
  clientY?: number;
  dropId?: string;
};

export function isDesktopShell(): boolean {
  return typeof window !== 'undefined' && Boolean(window.__JIUWEN_DESKTOP__);
}
