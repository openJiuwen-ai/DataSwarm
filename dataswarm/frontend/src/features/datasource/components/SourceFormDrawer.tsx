// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { AlertTriangle, CheckCircle2, Eye, EyeOff, Loader2 } from 'lucide-react';
import { confirmDialog } from '../../_shared/ui/Feedback';
import { dataSourceApi } from '../api/dataSourceApi';
import { useDataSourceStore } from '../store/dataSourceStore';
import type { DataSourceEntry, SourceFormParams, TestConnectionResult } from '../types/dataSource';
import { SourceDrawerFrame } from './SourceDrawerFrame';
import { DirectoryPathInput } from './DirectoryPathInput';
import { SourceTypeCascader } from './SourceTypeCascader';
import { SourceTypeDialog } from './SourceTypeDialog';
import {
  getFileSourceConfig,
  getRemoteFileConfig,
  REMOTE_FILE_FORMATS,
  type LocalFileSourceType,
} from '../fileSourceConfig';

export type SourceSubmitResult =
  { status: 'saved' | 'cancelled' } | { status: 'error'; message: string; error_code?: string };

export function SourceFormDrawer({
  source,
  initialType = '',
  onClose,
  onSubmit,
}: {
  source: DataSourceEntry | null;
  initialType?: string;
  onClose: () => void;
  onSubmit: (params: SourceFormParams) => Promise<SourceSubmitResult>;
}) {
  const { t, i18n } = useTranslation();
  const { sourceTypes, typesLoading, typesError, loadSourceTypes } = useDataSourceStore();
  const [type, setType] = useState(source?.type ?? initialType);
  const [step, setStep] = useState<1 | 2>(source || initialType ? 2 : 1);
  const [id, setId] = useState(source?.source_id ?? '');
  const [description, setDescription] = useState(source?.description ?? '');
  const [autoEnrich, setAutoEnrich] = useState(source?.auto_enrich ?? true);
  const [autoPublish, setAutoPublish] = useState(source?.auto_publish ?? true);
  const initialValues = useRef<Record<string, string>>(
    Object.fromEntries(
      (sourceTypes.find((entry) => entry.type_id === source?.type)?.fields ?? []).map((field) => [
        field.key,
        field.secret ? '' : String(source?.[field.key as keyof DataSourceEntry] ?? ''),
      ]),
    ),
  );
  const [values, setValues] = useState(initialValues.current);
  const initialized = useRef(Object.keys(initialValues.current).length > 0);
  const [validated, setValidated] = useState(false);
  const [testResult, setTestResult] = useState<TestConnectionResult | null>(null);
  const [submitError, setSubmitError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [testing, setTesting] = useState(false);
  const [show, setShow] = useState<Record<string, boolean>>({});
  const testRequest = useRef(0);
  const alive = useRef(true);
  useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
      testRequest.current += 1;
    };
  }, []);
  const entry = sourceTypes.find((item) => item.type_id === type);
  const fields = entry?.fields ?? [];
  const displayFields = [...fields].sort((a, b) => {
    const order = [
      'host',
      'port',
      'database',
      'schema',
      'user',
      'password',
      'path',
      'location',
      'be_host',
      'be_http_port',
    ];
    const ai = order.indexOf(a.key);
    const bi = order.indexOf(b.key);
    return (ai < 0 ? order.length : ai) - (bi < 0 ? order.length : bi);
  });
  useEffect(() => {
    if (!source || initialized.current) return;
    const schema = sourceTypes.find((item) => item.type_id === source.type);
    if (!schema?.fields.length) return;
    initialized.current = true;
    setType(source.type);
    setId(source.source_id ?? '');
    setDescription(source.description ?? '');
    setAutoEnrich(source.auto_enrich ?? true);
    setAutoPublish(source.auto_publish ?? true);
    const next = Object.fromEntries(
      (sourceTypes.find((item) => item.type_id === source.type)?.fields ?? []).map((field) => [
        field.key,
        field.secret ? '' : String(source[field.key as keyof DataSourceEntry] ?? ''),
      ]),
    );
    initialValues.current = next;
    setValues(next);
  }, [source, sourceTypes]);
  const initialDescription = useRef(source?.description ?? '');
  const dirty =
    type !== (source?.type ?? initialType) ||
    id !== (source?.source_id ?? '') ||
    description !== initialDescription.current ||
    autoEnrich !== (source?.auto_enrich ?? true) ||
    autoPublish !== (source?.auto_publish ?? true) ||
    Object.keys({ ...initialValues.current, ...values }).some(
      (key) => (values[key] ?? '') !== (initialValues.current[key] ?? ''),
    );
  const validId = /^[A-Za-z0-9_][A-Za-z0-9_-]{0,63}$/.test(id.trim());
  const fieldInvalid = (key: string, required: boolean) => {
    const value = values[key] ?? '';
    if (required && !value.trim()) return true;
    if (key === 'port' || key === 'be_http_port') {
      return value !== '' && (!/^\d+$/.test(value) || Number(value) < 1 || Number(value) > 65535);
    }
    return false;
  };
  const connectionInvalid = displayFields.some((field) => fieldInvalid(field.key, field.required));
  const schemaReady = entry?.available === true && fields.length > 0 && !typesLoading && !typesError;
  const invalidateTest = () => {
    testRequest.current += 1;
    setTesting(false);
    setTestResult(null);
    setSubmitError(null);
  };
  const params = (includeDescription = false): SourceFormParams => {
    const result: SourceFormParams = { source_id: id.trim(), type };
    displayFields.forEach((field) => {
      const value = values[field.key] ?? '';
      // 编辑态 secret 留空 → 哨兵：测试连接后端替换为已存密码；update 语义为沿用旧值
      if (source && field.secret && !value) {
        result[field.key] = '__KEEP__';
        return;
      }
      // number 字段留空必须原样传 ''（Number('')===0 会被后端判为非法端口）
      result[field.key] = field.input_type === 'number' && value !== '' ? Number(value) : value;
    });
    // 提交时始终带（编辑可清空）；连接测试不带，保持连接参数语义干净
    if (includeDescription) {
      result.description = description.trim();
      result.auto_enrich = autoEnrich;
      result.auto_publish = autoPublish;
    }
    return result;
  };
  const close = async () => {
    if (saving) return;
    if (
      dirty &&
      !(await confirmDialog({
        title: t('dataSource.form.discardTitle'),
        message: t('dataSource.form.discardConfirm'),
      }))
    )
      return;
    onClose();
  };
  const selectType = async (next: string) => {
    if (
      type &&
      next !== type &&
      !(await confirmDialog({
        title: t('dataSource.form.changeTypeTitle'),
        message: t('dataSource.form.changeTypeMessage'),
      }))
    )
      return false;
    if (next !== type) {
      setValues({});
      setShow({});
      invalidateTest();
      setValidated(false);
    }
    setType(next);
    setStep(2);
    return true;
  };
  const test = async () => {
    setValidated(true);
    if (!schemaReady || connectionInvalid) return;
    const request = ++testRequest.current;
    setTesting(true);
    setTestResult(null);
    try {
      // 编辑态密码留空（KEEP 哨兵）时后端按 source_id 回填已存密码，需带 workspace 定位源
      const workspaceId = useDataSourceStore.getState().activeWorkspaceId || undefined;
      const testParams = { ...params(), ...(workspaceId ? { workspace_id: workspaceId } : {}) };
      const result = await dataSourceApi.testConnection(testParams);
      if (request === testRequest.current && alive.current) setTestResult(result);
    } catch (error) {
      if (request === testRequest.current && alive.current)
        setTestResult({ ok: false, error: error instanceof Error ? error.message : String(error) });
    } finally {
      if (request === testRequest.current && alive.current) setTesting(false);
    }
  };
  const save = async () => {
    setValidated(true);
    if (!schemaReady || !validId || connectionInvalid || saving) return;
    setSaving(true);
    setSubmitError(null);
    try {
      const result = await onSubmit(params(true));
      if (!alive.current) return;
      if (result.status === 'saved') onClose();
      else if (result.status === 'error') {
        setSubmitError(result.message);
      }
    } catch (error) {
      if (alive.current) setSubmitError(error instanceof Error ? error.message : String(error));
    } finally {
      if (alive.current) setSaving(false);
    }
  };
  if (step === 1) return <SourceTypeDialog initialType={type} onClose={() => void close()} onSelect={selectType} />;
  const back = () => {
    invalidateTest();
    setStep(1);
  };
  return (
    <SourceDrawerFrame
      title={t(source ? 'dataSource.form.editTitle' : 'dataSource.form.createTitle')}
      step={source ? undefined : 2}
      onClose={() => void close()}
      busy={saving}
      footer={
        <>
          <button className="ds-button" onClick={() => void close()} disabled={saving}>
            {t('common.cancel')}
          </button>
          {!source && (
            <button className="ds-button" onClick={back} disabled={saving}>
              {t('dataSource.form.previous')}
            </button>
          )}
          <button className="ds-button" onClick={() => void test()} disabled={testing || saving || !schemaReady}>
            {testing && <Loader2 className="animate-spin" size={14} />}
            {t('dataSource.form.test')}
          </button>
          <button className="ds-button ds-button-primary" disabled={saving || !schemaReady} onClick={() => void save()}>
            {saving && <Loader2 className="animate-spin" size={14} />}
            {t(source ? 'common.save' : 'dataSource.form.create')}
          </button>
        </>
      }
    >
      {typesError && (
        <div className="ds-error" role="alert">
          {t('dataSource.typeDialog.loadFailed')}
          <button className="ds-button" onClick={() => void loadSourceTypes()}>
            {t('dataSource.typeDialog.refresh')}
          </button>
        </div>
      )}
      {typesLoading && (
        <div role="status" aria-label={t('common.loading')}>
          <Loader2 className="animate-spin" size={20} />
        </div>
      )}
      <section className="ds-form-section">
        <h3>{t('dataSource.form.basicTitle')}</h3>
        <div className="ds-field">
          <span>
            {t('dataSource.form.typeLabel')} <em>*</em>
          </span>
          <SourceTypeCascader
            value={type}
            sourceTypes={sourceTypes}
            disabled={!!source || saving}
            onSelect={selectType}
          />
        </div>
        <label className="ds-field">
          <span>
            {t('dataSource.form.sourceIdLabel')} <em>*</em>
          </span>
          <input
            className="ds-input"
            aria-invalid={validated && !validId}
            disabled={!!source || saving}
            maxLength={64}
            value={id}
            placeholder={t('dataSource.form.idPlaceholder')}
            onChange={(event) => {
              setId(event.target.value);
              invalidateTest();
            }}
          />
          {validated && !validId && <small className="ds-field-error">{t('dataSource.form.sourceIdInvalid')}</small>}
        </label>
        <label className="ds-field">
          <span>{t('dataSource.form.descriptionLabel')}</span>
          <textarea
            className="ds-input"
            rows={2}
            maxLength={500}
            disabled={saving}
            placeholder={t('dataSource.form.descriptionPlaceholder')}
            value={description}
            onChange={(event) => {
              setDescription(event.target.value);
            }}
          />
        </label>
        <div className="ds-field">
          <label className="ds-checkbox-inline">
            <input
              type="checkbox"
              checked={autoEnrich}
              disabled={saving}
              onChange={(event) => setAutoEnrich(event.target.checked)}
            />
            <span>{t('dataSource.form.autoEnrichLabel')}</span>
          </label>
          <small>{t('dataSource.form.autoEnrichHint')}</small>
        </div>
        <div className="ds-field">
          <label className="ds-checkbox-inline">
            <input
              type="checkbox"
              checked={autoPublish}
              disabled={saving}
              onChange={(event) => setAutoPublish(event.target.checked)}
            />
            <span>{t('dataSource.form.autoPublishLabel')}</span>
          </label>
          <small>{t('dataSource.form.autoPublishHint')}</small>
        </div>
      </section>
      <section className="ds-form-section">
        <h3>{t('dataSource.form.connectionTitle')}</h3>
        {displayFields.map((field) => {
          const bad = validated && fieldInvalid(field.key, field.required);
          // 缺翻译时回落到后端 schema 自带的 label，避免把 i18n key 原样渲染到表单上
          const label = t(`dataSource.form.${field.key}Label`, { defaultValue: field.label });
          const fileConfig = getFileSourceConfig(type);
          const isFilePath = fileConfig && field.key === fileConfig.field;
          const remoteConfig = getRemoteFileConfig(type);
          const isRemotePath = remoteConfig && field.key === remoteConfig.field;
          const isRemoteFormat = remoteConfig && field.key === 'format';
          return (
            <div className="ds-field" key={field.key}>
              <label htmlFor={`ds-field-${field.key}`}>
                {isFilePath
                  ? t(
                      fileConfig.database
                        ? 'dataSource.form.databaseFileLabel'
                        : fileConfig.supportsDirectory
                          ? 'dataSource.form.pathLabel'
                          : 'dataSource.form.filePathLabel',
                    )
                  : isRemotePath
                    ? t(
                        field.key === 'location'
                          ? 'dataSource.form.remoteAddressLabel'
                          : 'dataSource.form.remotePathLabel',
                      )
                    : label}{' '}
                {field.required && <em>*</em>}
              </label>
              <div className="ds-input-with-action">
                {isFilePath ? (
                  <DirectoryPathInput
                    key={type}
                    sourceType={type as LocalFileSourceType}
                    id={`ds-field-${field.key}`}
                    value={values[field.key] ?? ''}
                    placeholder={t('dataSource.form.filePathExample', { example: fileConfig.example })}
                    disabled={saving}
                    invalid={bad}
                    onChange={(path) => {
                      setValues((current) => ({ ...current, [field.key]: path }));
                      invalidateTest();
                    }}
                  />
                ) : isRemoteFormat ? (
                  <select
                    id={`ds-field-${field.key}`}
                    className="ds-input"
                    aria-invalid={bad}
                    disabled={saving}
                    value={values[field.key] ?? ''}
                    onChange={(event) => {
                      setValues((current) => ({ ...current, [field.key]: event.target.value }));
                      invalidateTest();
                    }}
                  >
                    <option value="">{t('dataSource.form.chooseFileFormat')}</option>
                    {REMOTE_FILE_FORMATS.map((format) => (
                      <option key={format} value={format}>
                        {format === 'parquet' ? 'Parquet' : format.toUpperCase()}
                      </option>
                    ))}
                  </select>
                ) : (
                  <input
                    id={`ds-field-${field.key}`}
                    className="ds-input"
                    aria-invalid={bad}
                    disabled={saving}
                    type={
                      field.secret && !show[field.key] ? 'password' : field.input_type === 'number' ? 'number' : 'text'
                    }
                    min={field.key === 'port' || field.key === 'be_http_port' ? 1 : undefined}
                    max={field.key === 'port' || field.key === 'be_http_port' ? 65535 : undefined}
                    autoComplete={field.secret ? 'new-password' : 'off'}
                    value={values[field.key] ?? ''}
                    placeholder={
                      isRemotePath
                        ? t('dataSource.form.filePathExample', { example: remoteConfig.example })
                        : field.placeholder
                    }
                    aria-describedby={isRemotePath ? `ds-field-${field.key}-hint` : undefined}
                    onChange={(event) => {
                      setValues((current) => ({ ...current, [field.key]: event.target.value }));
                      invalidateTest();
                    }}
                  />
                )}
                {field.secret && (
                  <button
                    type="button"
                    onClick={() => setShow((current) => ({ ...current, [field.key]: !current[field.key] }))}
                    title={t(show[field.key] ? 'dataSource.form.hidePassword' : 'dataSource.form.showPassword')}
                    aria-label={t(show[field.key] ? 'dataSource.form.hidePassword' : 'dataSource.form.showPassword')}
                  >
                    {show[field.key] ? <EyeOff size={16} /> : <Eye size={16} />}
                  </button>
                )}
              </div>
              {isRemotePath && (
                <small id={`ds-field-${field.key}-hint`}>{t(`dataSource.form.fileSources.${type}.hint`)}</small>
              )}
              {bad && (
                <small className="ds-field-error">
                  {t(
                    field.key === 'port' || field.key === 'be_http_port'
                      ? 'dataSource.form.portInvalid'
                      : 'dataSource.form.fieldRequired',
                    { field: label },
                  )}
                </small>
              )}
              {field.secret && source && <small>{t('dataSource.form.passwordKeepHint')}</small>}
              {(field.key === 'be_host' || field.key === 'be_http_port') &&
                i18n.exists(`dataSource.form.${field.key}Hint`) && (
                  <small>{t(`dataSource.form.${field.key}Hint`)}</small>
                )}
            </div>
          );
        })}
      </section>
      {testResult && (
        <div role="status" className={`ds-test-result ${testResult.ok ? 'is-ok' : 'is-error'}`}>
          {testResult.ok ? <CheckCircle2 size={16} /> : <AlertTriangle size={16} />}
          <span>
            {testResult.ok
              ? t('dataSource.form.testOk')
              : `${t('dataSource.form.testFailed')}: ${testResult.error ?? ''}`}
          </span>
        </div>
      )}
      {submitError && (
        <p className="ds-error" role="alert">
          {submitError}
        </p>
      )}
    </SourceDrawerFrame>
  );
}
