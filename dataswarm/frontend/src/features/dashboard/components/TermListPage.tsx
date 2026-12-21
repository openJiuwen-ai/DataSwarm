// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
/** 业务术语 CRUD 列表页（glossary P0）：搜索 + 三件套入口 + JSON 导入 + 投影重建。 */

import { useRef, useState } from 'react';
import { useDashboardStore } from '../store/dashboardStore';
import { TermFormDrawer } from './TermFormDrawer';
import { TermDetailDrawer } from './TermDetailDrawer';
import { Panel, EmptyState, Button, SolidButton, STATUS_DOT_TONE, StatusDot, Table } from '../../_shared/ui';
import { Pagination } from '../../../components/ui/Pagination/Pagination';
import { BookMarked, RefreshCw, Search } from 'lucide-react';
import type { TermDef } from '../types/dashboard';
import type { TermImportItem } from '../api/glossaryApi';
import { useTranslation } from 'react-i18next';

/** 与数据接入页 stamp() 同口径：ISO 时间截到分钟（YYYY-MM-DD HH:mm） */
function formatTime(value: string): string {
  return (value || '').slice(0, 16).replace('T', ' ');
}

export function TermListPage() {
  const { t } = useTranslation();
  const store = useDashboardStore();
  const [editing, setEditing] = useState<TermDef | null>(null);
  const [creating, setCreating] = useState(false);
  const [detail, setDetail] = useState<TermDef | null>(null);
  const [keyword, setKeyword] = useState('');
  const [reindexing, setReindexing] = useState(false);
  const [reindexNote, setReindexNote] = useState('');
  const [importing, setImporting] = useState(false);
  const [importNote, setImportNote] = useState('');
  const [importFailures, setImportFailures] = useState<{ name: string; reason: string }[]>([]);
  const fileInputRef = useRef<HTMLInputElement>(null);

  const handleDelete = async (id: string) => {
    await store.deleteTerm(id);
  };

  /** 导入 JSON 文件：兼容顶层数组与 {"items":[...]} 两种格式，单条失败不阻断整批 */
  const handleImportFile = async (file: File) => {
    setImporting(true);
    setImportNote('');
    setImportFailures([]);
    try {
      let parsed: unknown;
      try {
        parsed = JSON.parse(await file.text());
      } catch {
        setImportNote(t('glossary.list.importBadJson'));
        return;
      }
      const items = Array.isArray(parsed) ? parsed
        : parsed && typeof parsed === 'object' && Array.isArray((parsed as { items?: unknown }).items)
          ? (parsed as { items: TermImportItem[] }).items
          : null;
      if (!items || items.length === 0) {
        setImportNote(t('glossary.list.importEmpty'));
        return;
      }
      const result = await store.importTerms(items);
      if (result) {
        setImportNote(t('glossary.list.importDone', { imported: result.imported, updated: result.updated }));
        setImportFailures(result.failed.map((f) => ({ name: f.name || `#${f.index}`, reason: f.reason })));
      }
    } finally {
      setImporting(false);
      if (fileInputRef.current) fileInputRef.current.value = '';
    }
  };

  const handleSearch = async () => {
    // 搜索即新的结果集：回到第一页（对齐知识管理筛选变化回第一页的口径）
    await store.loadTerms(keyword.trim() || undefined, 1);
  };

  /** 运维兜底：清空向量投影并全量重建（图 merge 幂等无需清） */
  const handleReindex = async () => {
    setReindexing(true);
    setReindexNote('');
    try {
      const result = await store.reindexTerms();
      if (result) {
        setReindexNote(t('glossary.list.reindexDone', {
          graph: t(`glossary.sync.${result.graph.status}`),
          vector: t(`glossary.sync.${result.vector.status}`),
        }));
      }
    } finally {
      setReindexing(false);
    }
  };

  const openDetail = async (term: TermDef) => {
    setDetail(term);
  };

  const headers = ['name', 'synonyms', 'definition', 'status', 'updatedAt', 'actions'].map((key) => t(`glossary.list.headers.${key}`));

  const paginationLabels = {
    total: t('common.pagination.total', { count: store.termsTotal }),
    pageSize: t('common.pagination.pageSize'),
    previous: t('common.pagination.previous'),
    next: t('common.pagination.next'),
    page: (page: number) => t('common.pagination.page', { page }),
    navLabel: t('common.pagination.navLabel'),
  };

  const rows = store.terms.map((term) => [
    <span className="font-medium text-text-strong">{term.name}</span>,
    <span className="text-xs text-text-muted">{term.synonyms_list?.join(' / ') || '—'}</span>,
    <span className="text-xs text-text-muted">{term.definition.length > 60 ? `${term.definition.slice(0, 60)}…` : term.definition}</span>,
    <StatusDot
      tone={term.status === 'active' ? STATUS_DOT_TONE.success
        : term.status === 'inactive' ? STATUS_DOT_TONE.warning : STATUS_DOT_TONE.draft}
      label={t(`glossary.status.${term.status}`)}
    />,
    <span className="whitespace-nowrap text-xs text-text-muted">{formatTime(term.updated_at)}</span>,
    // 行内文字动作：对齐数据接入 ds-action-link（accent 蓝，删除红）
    <div className="flex items-center gap-3">
      <button className="cursor-pointer whitespace-nowrap border-0 bg-transparent p-0 text-sm text-[var(--color-chat-accent)] hover:opacity-80" onClick={() => void openDetail(term)}>
        {t('glossary.list.details')}
      </button>
      <button className="cursor-pointer whitespace-nowrap border-0 bg-transparent p-0 text-sm text-[var(--color-chat-accent)] hover:opacity-80" onClick={() => setEditing(term)}>
        {t('glossary.list.edit')}
      </button>
      <button className="cursor-pointer whitespace-nowrap border-0 bg-transparent p-0 text-sm text-[var(--color-feedback-danger)] hover:opacity-80" onClick={() => void handleDelete(term.term_id)}>
        {t('common.delete')}
      </button>
    </div>,
  ]);

  return (
    <div>
      <div className="dw-page-head mb-4 flex items-start justify-between gap-3">
        <div>
          <h2 className="dw-page-title-xl">{t('glossary.list.title')}</h2>
          <p>{t('glossary.list.subtitle')}</p>
        </div>
        <div className="flex items-center gap-2">
          <input
            ref={fileInputRef}
            type="file"
            accept=".json,application/json"
            className="hidden"
            onChange={(e) => {
              const file = e.target.files?.[0];
              if (file) void handleImportFile(file);
            }}
          />
          <SolidButton loading={importing} onClick={() => fileInputRef.current?.click()} title={t('glossary.list.importHint')}>
            {t('glossary.list.import')}
          </SolidButton>
          <SolidButton loading={reindexing} onClick={() => void handleReindex()}>
            {t('glossary.list.reindex')}
          </SolidButton>
          <SolidButton onClick={() => setCreating(true)}>
            {t('glossary.list.create')}
          </SolidButton>
        </div>
      </div>

      {reindexNote && (
        <div className="mb-4 rounded border border-accent/40 bg-accent-subtle px-3 py-2 text-xs text-text">{reindexNote}</div>
      )}

      {importNote && (
        <div className={`mb-4 rounded border px-3 py-2 text-xs ${importFailures.length > 0 ? 'border-danger/40 bg-danger-subtle text-danger' : 'border-accent/40 bg-accent-subtle text-text'}`}>
          <div>
            {importNote}
            {importFailures.length > 0 && `（${t('glossary.list.importFailedCount', { count: importFailures.length })}）`}
          </div>
          {importFailures.slice(0, 3).map((f, i) => (
            <div key={i} className="mt-1 text-danger/80">{f.name}：{f.reason}</div>
          ))}
          {importFailures.length > 3 && (
            <div className="mt-1 text-danger/60">{t('glossary.list.importMoreFailures', { count: importFailures.length - 3 })}</div>
          )}
        </div>
      )}

      <div className="mb-4 flex gap-2">
        <div className="relative flex-1 max-w-md">
          <Search size={14} className="absolute left-2.5 top-2.5 text-text-muted" />
          <input
            className="w-full rounded border border-line bg-bg py-1.5 pl-8 pr-3 text-xs text-text placeholder:text-text-muted focus:border-accent focus:outline-none"
            value={keyword}
            onChange={(e) => setKeyword(e.target.value)}
            onKeyDown={(e) => { if (e.key === 'Enter') void handleSearch(); }}
            placeholder={t('glossary.list.searchPlaceholder')}
          />
        </div>
        {/* 刷新：对齐数据接入 ds-icon-button（纯图标，紧挨搜索框） */}
        <button
          className="inline-flex h-8 w-8 flex-none items-center justify-center rounded-md border border-line bg-transparent text-text-muted hover:bg-secondary hover:text-text"
          onClick={() => void store.loadTerms(keyword.trim() || undefined)}
          title={t('common.refresh')} aria-label={t('common.refresh')}>
          <RefreshCw size={16} className={store.loading ? 'animate-spin' : ''} />
        </button>
        <Button variant="default" size="sm" onClick={() => void handleSearch()}>{t('glossary.list.search')}</Button>
      </div>

      {store.terms.length === 0 ? (
        <EmptyState
          icon={<BookMarked size={32} />}
          title={t('glossary.list.emptyTitle')}
          hint={t('glossary.list.emptyHint')}
          actionLabel={`+ ${t('glossary.list.create')}`}
          onAction={() => setCreating(true)}
        />
      ) : (
        <Panel title={t('glossary.list.count', { count: store.termsTotal })}>
          {/* 固定状态/时间/操作列宽：定义列吸收剩余空间，不再挤压相邻列导致「启用」与时间跨行；
              时间列按截到分钟的新格式（YYYY-MM-DD HH:mm）适配宽度 */}
          <Table headers={headers} rows={rows} mutedHead colWidths={['16%', '16%', 'auto', 104, 132, 176]} />
          {store.termsTotal > store.termsPageSize && (
            <div className="mt-3">
              <Pagination
                total={store.termsTotal}
                page={store.termsPage}
                pageSize={store.termsPageSize}
                onPageChange={(next) => void store.loadTerms(keyword.trim() || undefined, next)}
                onPageSizeChange={(size) => void store.loadTerms(keyword.trim() || undefined, 1, size)}
                labels={paginationLabels}
                loading={store.loading}
                pageSizeOptions={[10, 20, 50]}
              />
            </div>
          )}
        </Panel>
      )}

      {(creating || editing) && (
        <TermFormDrawer
          term={editing}
          onClose={() => { setCreating(false); setEditing(null); }}
          onSaved={() => { setCreating(false); setEditing(null); }}
        />
      )}

      {detail && (
        <TermDetailDrawer
          term={detail}
          onClose={() => setDetail(null)}
        />
      )}
    </div>
  );
}
