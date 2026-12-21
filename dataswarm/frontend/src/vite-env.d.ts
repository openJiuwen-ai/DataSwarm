/// <reference types="vite/client" />
/// <reference types="vite-plugin-svgr/client" />

interface ImportMetaEnv {
  readonly VITE_DATASWARM_ENGINE_URL?: string;
}

interface ImportMeta {
  readonly env: ImportMetaEnv;
}

interface Window {
  __JIUWEN_DESKTOP__?: boolean;
  pywebview?: {
    api?: {
      select_project_directory?: () => Promise<string | null> | string | null;
      select_local_file_path?: (
        initialPath?: string | null,
        title?: string | null,
        extensions?: string[] | null,
      ) => Promise<string | null> | string | null;
    };
  };
}
