// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import { useCallback, useEffect, useRef, useState, type DragEvent } from 'react';
import { useTranslation } from 'react-i18next';
import { File, FolderOpen, Loader2 } from 'lucide-react';
import {
  DESKTOP_LOCAL_FILES_EVENT,
  DESKTOP_FILE_DRAG_EVENT,
  isDesktopShell,
  type DesktopLocalFilesEventDetail,
} from '../../workspace/localFilePicker';
import {
  isLikelyAbsolutePath,
  selectProjectDirectory,
  selectProjectFile,
} from '../../workspace/projectDirectoryPicker';
import { getFileSourceConfig, type LocalFileSourceType } from '../fileSourceConfig';

type DirectoryPathInputProps = {
  sourceType: LocalFileSourceType;
  id: string;
  value: string;
  placeholder: string;
  disabled: boolean;
  invalid: boolean;
  onChange: (path: string) => void;
};

type FileSystemEntryLike = { isDirectory?: boolean };
type DroppedFile = File & { path?: string };
type DataTransferItemWithEntry = DataTransferItem & {
  webkitGetAsEntry?: () => FileSystemEntryLike | null;
};

const DROP_ACCEPT_WINDOW_MS = 1200;

function desktopDirectories(detail: DesktopLocalFilesEventDetail | null | undefined): string[] {
  const directories = Array.isArray(detail?.directories) ? detail.directories : [];
  return directories.filter((path): path is string => typeof path === 'string' && isLikelyAbsolutePath(path));
}

function browserDroppedDirectory(dataTransfer: DataTransfer): { directory: boolean; path?: string } {
  for (const rawItem of Array.from(dataTransfer.items)) {
    const item = rawItem as DataTransferItemWithEntry;
    const entry = item.webkitGetAsEntry?.();
    if (!entry?.isDirectory) continue;
    const path = (item.getAsFile() as DroppedFile | null)?.path?.trim();
    return { directory: true, ...(path && isLikelyAbsolutePath(path) ? { path } : {}) };
  }
  return { directory: false };
}

export function DirectoryPathInput({
  sourceType,
  id,
  value,
  placeholder,
  disabled,
  invalid,
  onChange,
}: DirectoryPathInputProps) {
  const { t } = useTranslation();
  const config = getFileSourceConfig(sourceType)!;
  const desktopShell = isDesktopShell();
  const [dragActive, setDragActive] = useState(false);
  const [selecting, setSelecting] = useState<'file' | 'directory' | null>(null);
  const [dropError, setDropError] = useState<string | null>(null);
  const dropZoneRef = useRef<HTMLDivElement>(null);
  const dropAcceptUntilRef = useRef(0);
  const lastDropIdRef = useRef<string | null>(null);

  const acceptDirectory = useCallback(
    (path: string) => {
      setDragActive(false);
      setDropError(null);
      onChange(path);
    },
    [onChange],
  );

  useEffect(() => {
    const onDesktopLocalFiles = (event: Event) => {
      if (disabled || !config.supportsDirectory) return;
      const detail = (event as CustomEvent<DesktopLocalFilesEventDetail>).detail;
      if (detail?.source && detail.source !== 'drop') return;
      const directories = desktopDirectories(detail);
      if (!directories.length) return;
      const dropId = typeof detail?.dropId === 'string' ? detail.dropId : null;
      if (dropId && lastDropIdRef.current === dropId) return;

      const clientX = detail?.clientX;
      const clientY = detail?.clientY;
      const hit =
        typeof clientX === 'number' && typeof clientY === 'number' ? document.elementFromPoint(clientX, clientY) : null;
      const droppedOnField = Boolean(hit && dropZoneRef.current?.contains(hit));
      const recentlyEntered = Date.now() <= dropAcceptUntilRef.current;
      if (!droppedOnField && !recentlyEntered) return;

      if (dropId) lastDropIdRef.current = dropId;
      acceptDirectory(directories[0]);
    };
    window.addEventListener(DESKTOP_LOCAL_FILES_EVENT, onDesktopLocalFiles as EventListener);
    return () => window.removeEventListener(DESKTOP_LOCAL_FILES_EVENT, onDesktopLocalFiles as EventListener);
  }, [acceptDirectory, config.supportsDirectory, disabled]);

  useEffect(() => {
    const onDesktopFileDrag = (event: Event) => {
      const active = Boolean((event as CustomEvent<{ active?: boolean }>).detail?.active);
      if (!active) setDragActive(false);
    };
    window.addEventListener(DESKTOP_FILE_DRAG_EVENT, onDesktopFileDrag as EventListener);
    return () => window.removeEventListener(DESKTOP_FILE_DRAG_EVENT, onDesktopFileDrag as EventListener);
  }, []);

  const selectDirectory = async () => {
    if (disabled || selecting) return;
    setSelecting('directory');
    setDropError(null);
    try {
      const result = await selectProjectDirectory({
        initialDir: isLikelyAbsolutePath(value) ? value : undefined,
      });
      if (result.ok) {
        acceptDirectory(result.path);
      } else if (result.reason === 'unsupported') {
        setDropError(t('dataSource.form.serverDirectoryPickerUnavailable'));
      } else if (result.reason !== 'cancelled') {
        setDropError(result.message || t('dataSource.form.directorySelectFailed'));
      }
    } finally {
      setSelecting(null);
    }
  };

  const selectFile = async () => {
    if (disabled || selecting) return;
    setSelecting('file');
    setDropError(null);
    try {
      const result = await selectProjectFile({
        initialPath: isLikelyAbsolutePath(value) ? value : undefined,
        title: t('dataSource.form.selectSourceFile', {
          type: config.label,
        }),
        extensions: config.extensions,
      });
      if (result.ok) {
        if (
          !config.database &&
          !config.extensions.some((extension) => result.path.toLowerCase().endsWith(extension))
        ) {
          setDropError(t('dataSource.form.unsupportedFileFormat', { formats: config.extensions.join(', ') }));
          return;
        }
        acceptDirectory(result.path);
      } else if (result.reason === 'unsupported') {
        setDropError(t('dataSource.form.serverFilePickerUnavailable'));
      } else if (result.reason !== 'cancelled') {
        setDropError(result.message || t('dataSource.form.fileSelectFailed'));
      }
    } finally {
      setSelecting(null);
    }
  };

  const markDragActive = (event: DragEvent<HTMLDivElement>) => {
    if (
      !desktopShell ||
      disabled ||
      !config.supportsDirectory ||
      !Array.from(event.dataTransfer.types).includes('Files')
    )
      return;
    event.preventDefault();
    event.dataTransfer.dropEffect = 'copy';
    dropAcceptUntilRef.current = Date.now() + DROP_ACCEPT_WINDOW_MS;
    setDragActive(true);
  };

  const handleDrop = (event: DragEvent<HTMLDivElement>) => {
    if (disabled || !Array.from(event.dataTransfer.types).includes('Files')) return;
    event.preventDefault();
    setDragActive(false);
    if (!desktopShell || !config.supportsDirectory) return;
    const dropped = browserDroppedDirectory(event.dataTransfer);
    if (!dropped.directory) {
      return;
    }
    if (!dropped.path) {
      // WebView2 supplies the absolute path through DESKTOP_LOCAL_FILES_EVENT.
      return;
    }
    acceptDirectory(dropped.path);
  };

  return (
    <>
      <div
        ref={dropZoneRef}
        className={`ds-directory-path${dragActive ? ' is-dragging' : ''}`}
        data-datasource-directory-drop={config.supportsDirectory ? '' : undefined}
        onDragEnter={markDragActive}
        onDragOver={markDragActive}
        onDragLeave={(event) => {
          if (!event.currentTarget.contains(event.relatedTarget as Node | null)) setDragActive(false);
        }}
        onDrop={handleDrop}
      >
        <input
          id={id}
          className="ds-input"
          aria-invalid={invalid}
          aria-describedby={`${id}-hint`}
          disabled={disabled}
          type="text"
          autoComplete="off"
          value={value}
          placeholder={dragActive ? t('dataSource.form.directoryDropActive') : placeholder}
          onChange={(event) => {
            setDropError(null);
            onChange(event.target.value);
          }}
        />
        <div className="ds-path-actions">
          <button
            type="button"
            className="ds-directory-select"
            disabled={disabled || selecting !== null}
            onClick={() => void selectFile()}
          >
            {selecting === 'file' ? <Loader2 className="animate-spin" size={15} /> : <File size={15} />}
            {t('dataSource.form.selectFile')}
          </button>
          {config.supportsDirectory && (
            <button
              type="button"
              className="ds-directory-select"
              disabled={disabled || selecting !== null}
              onClick={() => void selectDirectory()}
            >
              {selecting === 'directory' ? <Loader2 className="animate-spin" size={15} /> : <FolderOpen size={15} />}
              {t('dataSource.form.selectDirectory')}
            </button>
          )}
        </div>
      </div>
      <small id={`${id}-hint`}>{t(`dataSource.form.fileSources.${sourceType}.hint`)}</small>
      {config.supportsDirectory && <small>{t('dataSource.form.directoryPickerHint')}</small>}
      {desktopShell && config.supportsDirectory && <small>{t('dataSource.form.directoryDropHint')}</small>}
      {dropError && (
        <small className="ds-field-error" role="alert">
          {dropError}
        </small>
      )}
    </>
  );
}
