// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import { useTranslation } from 'react-i18next';
import { getFileSourceConfig, getSourceFormats } from '../fileSourceConfig';

export function SourceTypeCopy({ type, label }: { type: string; label: string }) {
  const { t } = useTranslation();
  const formats = getSourceFormats(type);
  return (
    <span className="ds-type-copy">
      <span className="ds-type-label">{label}</span>
      {formats && (
        <span className="ds-source-formats">
          {t(
            getFileSourceConfig(type)?.database
              ? 'dataSource.form.databaseFormats'
              : 'dataSource.form.supportedFormats',
            { formats, type: getFileSourceConfig(type)?.label ?? label },
          )}
        </span>
      )}
    </span>
  );
}
