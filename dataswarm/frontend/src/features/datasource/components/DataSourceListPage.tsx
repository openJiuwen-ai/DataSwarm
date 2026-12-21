// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import { useEffect, useMemo, useState } from 'react';
import { createPortal } from 'react-dom';
import { useTranslation } from 'react-i18next';
import {
  AlertTriangle,
  CheckCircle2,
  Copy,
  Loader2,
  RefreshCw,
  Search,
} from 'lucide-react';
import { Empty } from '../../_shared/ui/Ui';
import { Pagination } from '../../../components/ui/Pagination/Pagination';
import { confirmDialog, toast } from '../../_shared/ui/Feedback';
import { dataSourceApi } from '../api/dataSourceApi';
import { navigateToKnowledgeReview } from '../../dashboard/components/knowledgeNav';
import { useKnowledgeDerivationNotice } from '../../../stores/knowledgeDerivationNoticeStore';
import { useDataSourceStore } from '../store/dataSourceStore';
import { useDatasourceWorkspaceStore } from '../../../stores/datasourceWorkspaceStore';
import { SourceBrand } from './SourceBrand';
import { SourceTypeCopy } from './SourceTypeCopy';
import { SourceFormDrawer, type SourceSubmitResult } from './SourceFormDrawer';
import type { DataSourceEntry, KnowledgeDerivationStatus, SourceFormParams, SourceMutationResult } from '../types/dataSource';
import { writeClipboard } from '../../trajectory/primitives/clipboard';

function lines(source: DataSourceEntry) {
  return (['host', 'port', 'database', 'user', 'path', 'location'] as const)
    .filter((key) => source[key] !== undefined && source[key] !== '')
    .map((key) => ({ key, value: String(source[key]) }));
}
function stamp(value?: string) {
  return value ? value.replace('T', ' ').slice(0, 16) : '-';
}

/** 知识派生状态：运行中显示进度（可取消），失败/超时/取消给重试，常态显示候选计数。 */
function DeriveStatusCell({ status, busy, onRetry, onCancel }: {
  status?: KnowledgeDerivationStatus;
  busy: boolean;
  onRetry: () => void;
  onCancel: () => void;
}) {
  const { t } = useTranslation();
  if (!status) {
    return (
      <span className="ds-derive-status" role="cell">
        {t('dataSource.list.deriveIdle')}
      </span>
    );
  }
  if (status.status === 'queued' || status.status === 'running') {
    const cancelling = status.cancel_requested === true;
    return (
      <span className="ds-derive-status is-running" role="cell" title={status.error || ''}>
        <Loader2 size={12} className="animate-spin" />
        {cancelling
          ? t('dataSource.list.deriveCancelling', { done: status.tables_done ?? 0, total: status.tables_total ?? 0 })
          : t('dataSource.list.deriveRunning', { done: status.tables_done ?? 0, total: status.tables_total ?? 0 })}
        <button className="ds-action-link" disabled={busy || cancelling} onClick={onCancel}>
          {t('dataSource.list.deriveCancel')}
        </button>
      </span>
    );
  }
  if (status.status === 'failed' || status.status === 'timeout' || status.status === 'cancelled') {
    return (
      <span className="ds-derive-status is-error" role="cell" title={status.error || ''}>
        <AlertTriangle size={12} />
        {t(status.status === 'timeout'
          ? 'dataSource.list.deriveTimeout'
          : status.status === 'cancelled'
            ? 'dataSource.list.deriveCancelled'
            : 'dataSource.list.deriveFailed')}
        <button className="ds-action-link" disabled={busy} onClick={onRetry}>
          {t('dataSource.list.deriveRetry')}
        </button>
      </span>
    );
  }
  const candidates = status.candidates ?? 0;
  return (
    <span className="ds-derive-status" role="cell"
      title={t('dataSource.list.deriveCountTooltip', { candidates, enriched: status.enriched ?? 0 })}>
      {candidates > 0 ? (
        <button className="ds-action-link" onClick={navigateToKnowledgeReview}
          title={t('dataSource.list.deriveGoReview')}>
          {status.enriched
            ? t('dataSource.list.deriveComplete', { n: candidates, m: status.enriched })
            : t('dataSource.list.deriveCandidates', { n: candidates })}
        </button>
      ) : t('dataSource.list.deriveIdle')}
    </span>
  );
}

export function DataSourceListPage() {
  const { t } = useTranslation();
  const store = useDataSourceStore();
  const { loadDatasources, loadSourceTypes } = store;
  const workspaceId = useDatasourceWorkspaceStore((state) => state.currentWorkspaceId);
  const loadWorkspaces = useDatasourceWorkspaceStore((state) => state.loadWorkspaces);
  const [formOpen, setFormOpen] = useState(false);
  const [editing, setEditing] = useState<DataSourceEntry | null>(null);
  const [type, setType] = useState('');
  const [keyword, setKeyword] = useState('');
  const [filter, setFilter] = useState('all');
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(5);
  const [menu, setMenu] = useState<string | null>(null);
  const [menuAnchor, setMenuAnchor] = useState<DOMRect | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  // 语义采集中（轮询最新 run 直到 published/failed 终态），key 为 source_id
  const [collecting, setCollecting] = useState<Set<string>>(new Set());
  useEffect(() => {
    if (!menu) return;
    const close = (event: MouseEvent) => {
      if (!(event.target as Element).closest('.ds-actions, .ds-menu')) setMenu(null);
    };
    const escape = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setMenu(null);
    };
    document.addEventListener('click', close);
    document.addEventListener('keydown', escape);
    const dismiss = () => setMenu(null);
    window.addEventListener('resize', dismiss);
    document.addEventListener('scroll', dismiss, true);
    return () => {
      document.removeEventListener('click', close);
      document.removeEventListener('keydown', escape);
      window.removeEventListener('resize', dismiss);
      document.removeEventListener('scroll', dismiss, true);
    };
  }, [menu]);
  useEffect(() => {
    setFormOpen(false);
    setEditing(null);
    setMenu(null);
    setKeyword('');
    setFilter('all');
    setPage(1);
    void loadDatasources(workspaceId);
  }, [workspaceId, loadDatasources]);
  useEffect(() => {
    void loadSourceTypes();
  }, [loadSourceTypes]);
  const available = store.sourceTypes.filter((entry) => entry.available === true && entry.fields.length > 0);
  const filtered = useMemo(
    () =>
      store.datasources.filter(
        (source) =>
          (filter === 'all' || source.type === filter) &&
          [source.source_id, source.workspace_name, source.type, source.ref, ...lines(source).map((line) => line.value)]
            .join(' ')
            .toLowerCase()
            .includes(keyword.trim().toLowerCase()),
      ),
    [filter, keyword, store.datasources],
  );
  const pageCount = Math.max(1, Math.ceil(filtered.length / pageSize));
  const rows = filtered.slice((page - 1) * pageSize, page * pageSize);
  useEffect(() => {
    if (page > pageCount) setPage(pageCount);
  }, [page, pageCount]);
  // 知识派生任务运行中：轮询列表直到任务结束（状态由服务端写回每个绑定源行）
  const derivationActive = store.datasources.some((source) => {
    const status = source.knowledge_derivation?.status;
    return status === 'queued' || status === 'running';
  });
  useEffect(() => {
    if (!derivationActive) return;
    // 静默刷新：轮询不进 loading 态，表格原地更新进度，避免反复卸载重挂闪烁
    const timer = window.setInterval(() => { void loadDatasources(workspaceId, { silent: true }); }, 3000);
    return () => window.clearInterval(timer);
  }, [derivationActive, workspaceId, loadDatasources]);
  const retryDerivation = async (sourceId: string) => {
    if (!workspaceId) return;
    try {
      const result = await dataSourceApi.runKnowledgeDerivation(workspaceId, sourceId);
      if (result.status !== 'queued' && result.status !== 'already_running') {
        toast.error(result.message || t('dataSource.list.deriveRetryFailed'));
        return;
      }
      toast.success(result.status === 'already_running'
        ? t('dataSource.list.deriveAlreadyRunning')
        : t('dataSource.list.deriveSubmitted'));
      if (result.status !== 'already_running') useKnowledgeDerivationNotice.getState().open(workspaceId, sourceId);
      void loadDatasources(workspaceId, { silent: true });
    } catch (error) {
      toast.error(error instanceof Error ? error.message : t('dataSource.list.deriveRetryFailed'));
    }
  };
  const cancelDerivation = async (sourceId: string) => {
    if (!workspaceId) return;
    try {
      const result = await dataSourceApi.cancelKnowledgeDerivation(workspaceId, sourceId);
      toast.success(result.status === 'not_running'
        ? t('dataSource.list.deriveCancelNotRunning')
        : t('dataSource.list.deriveCancelSubmitted'));
      void loadDatasources(workspaceId, { silent: true });
    } catch (error) {
      toast.error(error instanceof Error ? error.message : t('dataSource.list.deriveCancelFailed'));
    }
  };
  // 手动语义采集：触发后轮询该源最新 run，到终态给出成功/失败提示（失败信息取 error_json.message）
  const startSemanticCollect = async (source: DataSourceEntry) => {
    const sourceId = source.source_id;
    if (!sourceId || collecting.has(sourceId)) return;
    try {
      await dataSourceApi.startSemanticRun(sourceId, workspaceId || undefined);
      setCollecting((prev) => new Set(prev).add(sourceId));
      toast.success(t('dataSource.list.semanticSubmitted'));
    } catch (error) {
      toast.error(error instanceof Error ? error.message : t('dataSource.list.semanticFailed', { id: sourceId }));
    }
  };
  useEffect(() => {
    if (collecting.size === 0) return;
    const timer = window.setInterval(() => {
      void (async () => {
        for (const sourceId of collecting) {
          try {
            const { runs } = await dataSourceApi.listSemanticRuns(sourceId, workspaceId || undefined);
            const latest = runs[0];
            if (!latest || ['queued', 'running', 'staged'].includes(latest.status)) continue;
            setCollecting((prev) => {
              const next = new Set(prev);
              next.delete(sourceId);
              return next;
            });
            if (latest.status === 'published') {
              toast.success(t('dataSource.list.semanticDone', { id: sourceId }));
            } else {
              let message = '';
              if (latest.error_json) {
                try {
                  message = String(JSON.parse(latest.error_json).message ?? latest.error_json);
                } catch {
                  message = latest.error_json;
                }
              }
              toast.error(`${t('dataSource.list.semanticFailed', { id: sourceId })}${message ? `: ${message}` : ''}`);
            }
          } catch {
            // 轮询失败（网络抖动等）静默，下一轮再查
          }
        }
      })();
    }, 3000);
    return () => window.clearInterval(timer);
  }, [collecting, workspaceId, t]);
  const mutationError = (result: SourceMutationResult) =>
    result.error_code === 'SOURCE_ALREADY_BOUND'
      ? t('dataSource.form.sourceAlreadyBound')
      : result.error_code === 'DB_NOT_FOUND'
        ? t('dataSource.form.databaseNotFound')
        : result.error_code === 'TEST_FAILED'
          ? `${t('dataSource.form.testFailedOnSave')}: ${result.error ?? ''}`
          : result.error || t('dataSource.form.createFailed');
  const submit = async (params: SourceFormParams): Promise<SourceSubmitResult> => {
    if (editing) {
      const result = await store.updateSource(params);
      if (result.ok) toast.success(t('dataSource.form.saved'));
      return result.ok
        ? { status: 'saved' }
        : { status: 'error', message: mutationError(result), error_code: result.error_code };
    }
    const result = await store.createSource({ ...params, workspace_id: workspaceId || undefined });
    if (result.ok) {
      await loadWorkspaces();
      toast.success(t('dataSource.form.created'));
      if (workspaceId && params.source_id && result.schema_derivation?.status === 'queued') {
        useKnowledgeDerivationNotice.getState().open(workspaceId, params.source_id);
      }
    }
    return result.ok
      ? { status: 'saved' }
      : { status: 'error', message: mutationError(result), error_code: result.error_code };
  };
  const closeForm = () => {
    setFormOpen(false);
    setEditing(null);
  };
  const edit = (source: DataSourceEntry) => {
    setEditing(source);
    setType(source.type);
    setFormOpen(true);
    setMenu(null);
  };
  const remove = async (source: DataSourceEntry) => {
    setMenu(null);
    const id = source.source_id || source.ref;
    if (
      !(await confirmDialog({
        title: t('dataSource.list.deleteConfirmTitle'),
        message: t('dataSource.list.deleteConfirmMessage', { id }),
        danger: true,
      }))
    )
      return;
    setBusy(id);
    let result = await store.deleteSource(id);
    if (
      !result.ok &&
      result.error_code === 'DATASOURCE_BOUND_TO_WORKSPACE' &&
      (await confirmDialog({
        title: t('datasourceWorkspace.deleteBoundConfirmTitle'),
        message: `${t('datasourceWorkspace.deleteBoundConfirmMessage')} ${(result.detail?.workspaces ?? []).join(', ')}`,
        danger: true,
      }))
    )
      result = await store.deleteSource(id, true);
    setBusy(null);
    if (result.ok) {
      await loadWorkspaces();
      toast.success(t('dataSource.list.deleted'));
    } else if (result.error_code !== 'DATASOURCE_BOUND_TO_WORKSPACE') toast.error(mutationError(result));
  };
  const copy = async (value: string) => {
    if (await writeClipboard(value)) {
      toast.success(t('dataSource.list.copied'));
    } else toast.error(t('dataSource.list.copyFailed'));
  };
  return (
    <div className="datasource-page">
      <header className="ds-page-header">
        <h1>{t('dataSource.list.title')}</h1>
        <p>{t('dataSource.list.subtitle')}</p>
      </header>
      {store.error && (
        <div className="ds-alert">
          <AlertTriangle size={16} />
          {store.error}
        </div>
      )}
      {store.yamlWorkspace && (
        <div className="ds-alert ds-alert-warn">
          <AlertTriangle size={16} />
          {t('datasourceWorkspace.yamlReadOnlyNotice')}
        </div>
      )}
      <section className="ds-quick">
        <h2>{t('dataSource.list.quickTitle')}</h2>
        <div className="ds-quick-band">
          {store.typesError && (
            <div className="ds-error" role="alert">
              {t('dataSource.typeDialog.loadFailed')}
              <button className="ds-button" onClick={() => void loadSourceTypes()}>
                {t('dataSource.typeDialog.refresh')}
              </button>
            </div>
          )}
          <div className="ds-quick-grid">
            {available.map((entry) => (
              <button
                key={entry.type_id}
                disabled={store.yamlWorkspace || store.loading || store.typesLoading || !!store.typesError}
                className="ds-quick-card"
                onClick={() => {
                  setEditing(null);
                  setType(entry.type_id);
                  setFormOpen(true);
                }}
              >
                <SourceBrand type={entry.type_id} />
                <SourceTypeCopy type={entry.type_id} label={entry.label} />
              </button>
            ))}
          </div>
        </div>
      </section>
      <section className="ds-list">
        <div className="ds-list-heading">
          <div>
            <h2>
              {t('dataSource.list.tableTitle')} ({filtered.length})
            </h2>
          </div>
          {!store.yamlWorkspace && (
            <button
              className="ds-button ds-button-primary ds-add"
              disabled={store.loading}
              onClick={() => {
                setType('');
                setEditing(null);
                setFormOpen(true);
              }}
            >
              {t('dataSource.list.addSource')}
            </button>
          )}
        </div>
        <div className="ds-toolbar">
          <select
            aria-label={t('dataSource.list.typeColumn')}
            value={filter}
            onChange={(event) => {
              setFilter(event.target.value);
              setPage(1);
            }}
          >
            <option value="all">{t('dataSource.list.allTypes')}</option>
            {[...new Set(store.datasources.map((entry) => entry.type))].map((typeId) => (
              <option key={typeId} value={typeId}>
                {store.sourceTypes.find((entry) => entry.type_id === typeId)?.label ?? typeId}
              </option>
            ))}
          </select>
          <label className="ds-search">
            <Search size={16} />
            <input
              value={keyword}
              aria-label={t('dataSource.list.searchPlaceholder')}
              onChange={(event) => {
                setKeyword(event.target.value);
                setPage(1);
              }}
              placeholder={t('dataSource.list.searchPlaceholder')}
            />
          </label>
          <button
            className="ds-icon-button ds-bordered"
            disabled={store.loading}
            onClick={() => void loadDatasources(workspaceId)}
            title={t('dataSource.list.refresh')}
            aria-label={t('dataSource.list.refresh')}
          >
            <RefreshCw size={16} className={store.loading ? 'animate-spin' : ''} />
          </button>
        </div>
        {store.loading ? (
          <div className="ds-empty" role="status" aria-label={t('common.loading')}>
            <Loader2 size={20} className="animate-spin" />
          </div>
        ) : rows.length === 0 ? (
          <Empty text={t('dataSource.list.empty')} />
        ) : (
          <>
            <div className="ds-table" role="table" aria-label={t('dataSource.list.tableTitle')}>
              <div className="ds-table-row ds-table-head" role="row">
                <span role="columnheader">{t('dataSource.list.nameColumn')}</span>
                <span role="columnheader">{t('dataSource.list.typeColumn')}</span>
                <span role="columnheader">{t('dataSource.list.connectionColumn')}</span>
                <span role="columnheader">{t('dataSource.list.descriptionColumn')}</span>
                <span role="columnheader">{t('dataSource.list.deriveColumn')}</span>
                <span role="columnheader">{t('dataSource.list.probeColumn')}</span>
                <span role="columnheader">{t('dataSource.list.createdAtColumn')}</span>
                <span role="columnheader">{t('dataSource.list.updatedAtColumn')}</span>
                <span role="columnheader">{t('dataSource.list.actionColumn')}</span>
              </div>
              {rows.map((source) => {
                const id = source.source_id || source.ref;
                const probe = store.probeResults[source.ref];
                const managed = source.managed === true && !store.yamlWorkspace && !source.read_only;
                const sourceType = store.sourceTypes.find((entry) => entry.type_id === source.type);
                const canCollect =
                  managed &&
                  !!source.source_id &&
                  sourceType?.available &&
                  sourceType.capabilities?.includes('semantic_collection');
                const connectionLines = lines(source);
                const connectionText = connectionLines
                  .map((line) => `${t(`dataSource.form.${line.key}Label`)}: ${line.value}`)
                  .join('\n');
                return (
                  <div className="ds-table-row" role="row" key={`${id}-${source.role}`}>
                    <div className="ds-name" role="cell">
                      <strong>
                        {source.managed ? source.source_id : source.workspace_name || source.source_id || source.type}
                      </strong>
                      <div className="ds-source-meta">
                        <span>
                          {source.config_source === 'yaml'
                            ? `YAML · ${t(source.role === 'business' ? 'dataSource.list.roleBusiness' : 'dataSource.list.readOnly')}`
                            : t('dataSource.list.managedBadge')}
                        </span>
                      </div>
                    </div>
                    <div className="ds-type" role="cell">
                      <SourceBrand type={source.type} />
                      <span>{sourceType?.label || source.type}</span>
                    </div>
                    <div className="ds-connection" role="cell">
                      <div className="ds-connection-header">
                        <div className="ds-connection-lines">
                          {connectionLines.map((line) => (
                            <span className="ds-connection-line" key={line.key}>
                              <span className="ds-connection-value" title={line.value}>
                                {t(`dataSource.form.${line.key}Label`)}: {line.value}
                              </span>
                            </span>
                          ))}
                        </div>
                        <button
                          className="ds-connection-copy"
                          disabled={!connectionText}
                          onClick={() => void copy(connectionText)}
                          title={t('dataSource.list.copyAll')}
                          aria-label={t('dataSource.list.copyAll')}
                        >
                          <Copy size={12} />
                        </button>
                      </div>
                    </div>
                    <small className="ds-description" role="cell" title={source.description || undefined}>
                      {source.description || '-'}
                    </small>
                    <DeriveStatusCell
                      status={source.knowledge_derivation}
                      busy={!!busy}
                      onRetry={() => { if (source.source_id) void retryDerivation(source.source_id); }}
                      onCancel={() => { if (source.source_id) void cancelDerivation(source.source_id); }}
                    />
                    <span
                      className={`ds-probe-status ${probe ? (probe.ok ? 'is-ok' : 'is-error') : ''}`}
                      role="cell"
                      title={probe?.error || source.error}
                    >
                      {store.probingRefs.has(source.ref) ? (
                        <Loader2 size={12} className="animate-spin" />
                      ) : probe?.ok ? (
                        <CheckCircle2 size={12} />
                      ) : probe ? (
                        <AlertTriangle size={12} />
                      ) : null}
                      {t(
                        store.probingRefs.has(source.ref)
                          ? 'common.loading'
                          : probe
                            ? probe.ok
                              ? 'dataSource.list.probeOk'
                              : 'dataSource.list.probeFailed'
                            : 'dataSource.list.unknownStatus',
                      )}
                    </span>
                    <small className="ds-time" role="cell">
                      {stamp(source.created_at)}
                    </small>
                    <small className="ds-time" role="cell">
                      {stamp(source.updated_at)}
                    </small>
                    <div className="ds-actions" role="cell">
                      {managed && (
                        <button
                          className="ds-action-link"
                          disabled={!!busy || store.typesLoading || !!store.typesError}
                          onClick={() => edit(source)}
                        >
                          {t('dataSource.list.edit')}
                        </button>
                      )}
                      {managed && (
                        <button
                          className="ds-action-link ds-action-danger"
                          disabled={!!busy}
                          onClick={() => void remove(source)}
                        >
                          {t('dataSource.list.delete')}
                        </button>
                      )}
                      <button
                        className="ds-action-link"
                        onClick={(event) => {
                          setMenuAnchor(event.currentTarget.getBoundingClientRect());
                          setMenu(menu === id ? null : id);
                        }}
                        title={t('dataSource.list.more')}
                        aria-expanded={menu === id}
                      >
                        {t('dataSource.list.more')}
                      </button>
                      {menu === id &&
                        menuAnchor &&
                        createPortal(
                          <div
                            className="ds-menu"
                            style={{
                              right: window.innerWidth - menuAnchor.right,
                              ...(menuAnchor.bottom > window.innerHeight / 2
                                ? { bottom: window.innerHeight - menuAnchor.top + 4 }
                                : { top: menuAnchor.bottom + 4 }),
                            }}
                          >
                            <button
                              disabled={store.probingRefs.has(source.ref)}
                              onClick={() => {
                                void store.probe(source.ref, source.workspace_id, source.source_id);
                                setMenu(null);
                              }}
                            >
                              {t('dataSource.list.probe')}
                            </button>
                            {canCollect && (
                              <button
                                disabled={collecting.has(id)}
                                onClick={() => {
                                  void startSemanticCollect(source);
                                  setMenu(null);
                                }}
                                title={t('dataSource.list.semanticActionTitle')}
                              >
                                {collecting.has(id)
                                  ? t('dataSource.list.semanticRunning')
                                  : t('dataSource.list.semanticAction')}
                              </button>
                            )}
                          </div>,
                          document.body,
                        )}
                    </div>
                  </div>
                );
              })}
            </div>
            <Pagination
              total={filtered.length}
              page={page}
              pageSize={pageSize}
              pageSizeOptions={[5, 10, 20, 50]}
              onPageChange={setPage}
              onPageSizeChange={(size) => {
                setPageSize(size);
                setPage(1);
              }}
              labels={{
                total: t('common.pagination.total', { count: filtered.length }),
                pageSize: t('common.pagination.pageSize'),
                previous: t('common.pagination.previous'),
                next: t('common.pagination.next'),
                page: (value) => t('common.pagination.page', { page: value }),
                navLabel: t('common.pagination.navLabel'),
              }}
            />
          </>
        )}
      </section>
      {formOpen && (
        <SourceFormDrawer key={workspaceId} source={editing} initialType={type} onClose={closeForm} onSubmit={submit} />
      )}
    </div>
  );
}
