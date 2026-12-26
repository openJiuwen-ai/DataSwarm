// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import { useMemo, useState, useRef } from 'react';
import { useContentMotion, WorkbenchDetails } from './motion';
import { ProgressiveText } from './ProgressiveText';
import { KnowledgeArrival } from './KnowledgeArrival';
import { ArrowLeft, ArrowRight, Database, Search } from 'lucide-react';
import { ProfileView } from './ProfileView';
import type { FieldContext } from './types';
import { semanticPath } from './links';
import { readable, record, records } from './workbenchModel';

interface ContextTable {
  id: string;
  label: string;
  name: string;
  source: string;
  snapshot: string;
  columns: Record<string, unknown>[];
  values: Record<string, unknown>[];
}

/** Browse only the material already saved for this analysis, grouped by source/table. */
export function ContextTables({
  contexts,
  workspaceId = '',
}: {
  contexts: Array<Record<string, unknown> | null | undefined>;
  /** 分析所在工作空间；字段画像外链带上它，避免打开时按全局空间解析失配 */
  workspaceId?: string;
}) {
  const [tableId, setTableId] = useState('');
  const [columnId, setColumnId] = useState('');
  const [query, setQuery] = useState('');
  const [page, setPage] = useState(1);
  const contentRef = useRef<HTMLElement>(null);
  useContentMotion(contentRef, `${tableId}:${columnId}:${page}`);
  const tables = useMemo(() => {
    const grouped = new Map<string, ContextTable>();
    for (const context of contexts) {
      for (const table of records(record(context?.packs).schema_tables)) {
        const name = String(table.table || table.name || '未命名数据表');
        const id = `${String(table.source_id || '')}:${String(table.table_id || name)}:${String(table.snapshot_id || '')}`;
        const current = grouped.get(id) ?? {
          id,
          label: String(table.comment || name),
          name,
          source: String(table.source_name || table.source_id || ''),
          snapshot: String(table.snapshot_id || ''),
          columns: [],
          values: [],
        };
        const columns = new Map(current.columns.map((column) => [String(column.node_id || column.name), column]));
        for (const column of records(table.columns)) columns.set(String(column.node_id || column.name), column);
        current.columns = [...columns.values()];
        const matched = records(context?.value_matches).filter(
          (value) => Boolean(table.table_id && value.table_id === table.table_id) || value.table === name,
        );
        const values = new Map(
          [...current.values, ...matched].map((value) => [
            String(value.value_id || `${value.column_id}:${value.value_text}`),
            value,
          ]),
        );
        current.values = [...values.values()];
        grouped.set(id, current);
      }
    }
    return [...grouped.values()];
  }, [contexts]);
  if (!tables.length) return null;
  const table = tables.find((item) => item.id === tableId) ?? tables[0];
  const filtered = table.columns.filter((column) =>
    `${String(column.name || '')} ${String(column.comment || '')}`.toLowerCase().includes(query.toLowerCase()),
  );
  const pages = Math.max(1, Math.ceil(filtered.length / 8));
  const activePage = Math.min(page, pages);
  const column = table.columns.find((item) => String(item.node_id || item.name) === columnId);
  const observed = table.columns.filter((item) => record(item.field_context).status === 'observed').length;
  const profile = record(column?.field_context) as unknown as FieldContext;
  const values = column
    ? [
        ...records(column.value_candidates),
        ...table.values.filter(
          (value) => Boolean(column.node_id && value.column_id === column.node_id) || value.column === column.name,
        ),
      ]
    : [];
  return (
    <section ref={contentRef} className="aw-context-tables" aria-label="本次使用的数据表">
      <div className="aw-between">
        <h4>
          <Database size={16} />
          本次使用的数据表
        </h4>
        <span className="aw-badge">{tables.length} 张表</span>
      </div>
      <label className="aw-field-label">
        选择数据表
        <select
          aria-label="知识数据表"
          value={table.id}
          onChange={(event) => {
            setTableId(event.target.value);
            setColumnId('');
            setQuery('');
            setPage(1);
          }}
        >
          {tables.map((item) => (
            <option value={item.id} key={item.id}>
              {item.source ? `${item.source} / ` : ''}
              {item.label}
            </option>
          ))}
        </select>
      </label>
      <KnowledgeArrival className="aw-table-overview" identity={`table:${table.id}`} snapshot={table.label}>
        <strong>
          <ProgressiveText text={table.label} itemKey={`table:${table.id}:name`} />
        </strong>
        <p>
          <ProgressiveText
            text={`${table.columns.length} 个已记录字段 · ${observed} 个字段有画像 · ${table.values.length} 项取值线索`}
            itemKey={`table:${table.id}:summary`}
          />
        </p>
        <small>
          来源：{table.source || '未记录'}
          {table.snapshot ? ` · 快照：${table.snapshot}` : ''}
        </small>
      </KnowledgeArrival>
      <p>先看表信息，再选择字段查看具体内容。这里保留的是本次分析材料，查看不会重新取数。</p>
      {column ? (
        <KnowledgeArrival
          className="aw-context-column"
          identity={`column:${table.id}:${column.name}`}
          snapshot={column}
        >
          <button className="aw-text-button" onClick={() => setColumnId('')}>
            <ArrowLeft size={14} />
            返回字段列表
          </button>
          <h4>
            <ProgressiveText
              text={String(column.comment || column.name)}
              itemKey={`column:${table.id}:${column.name}:title`}
            />
          </h4>
          <code>
            {table.name}.{String(column.name)}
          </code>
          {values.length > 0 && (
            <WorkbenchDetails title={`取值线索 · ${values.length} 项`}>
              {values.slice(0, 20).map((value, index) => (
                <p key={index}>
                  <ProgressiveText text={readable(value.value_text ?? value.value ?? value.label)} />
                </p>
              ))}
              {values.length > 20 && <p>仅展示前 20 项。</p>}
              <small>匹配到的值，不自动代表已经采用筛选条件。</small>
            </WorkbenchDetails>
          )}
          <ProfileView
            context={column.field_context ? profile : undefined}
            renderValue={(value, key) => (
              <ProgressiveText text={String(value)} inline itemKey={`profile:${table.id}:${column.name}:${key}`} />
            )}
          />
          {Boolean(column.node_id) && (
            <a
              href={semanticPath('profile', String(column.node_id), '', workspaceId)}
              target="_blank"
              rel="noreferrer"
            >
              查看当前字段资料 ↗
            </a>
          )}
        </KnowledgeArrival>
      ) : (
        <>
          <label className="aw-field-search">
            <Search size={14} />
            <input
              aria-label="搜索知识字段"
              value={query}
              onChange={(event) => {
                setQuery(event.target.value);
                setPage(1);
              }}
              placeholder="搜索这张表的字段…"
            />
          </label>
          <div className="aw-context-columns">
            <div className="aw-context-column-head">
              <span>字段与业务含义</span>
              <span>资料状态</span>
            </div>
            {filtered.slice((activePage - 1) * 8, activePage * 8).map((item, index) => (
              <KnowledgeArrival
                identity={`field:${table.id}:${item.node_id || item.name}`}
                snapshot={item}
                delay={index * 65}
                key={String(item.node_id || item.name)}
                onClick={() => setColumnId(String(item.node_id || item.name))}
              >
                <span>
                  <b>
                    <ProgressiveText
                      text={String(item.comment || item.name)}
                      inline
                      itemKey={`field:${table.id}:${item.name}:label`}
                      delayMs={index * 65}
                    />
                  </b>
                  <small>
                    <ProgressiveText
                      text={`${String(item.name)} · ${String(item.type || item.data_type || '')}`}
                      inline
                      itemKey={`field:${table.id}:${item.name}:type`}
                      delayMs={index * 65 + 80}
                    />
                  </small>
                </span>
                <span>
                  {record(item.field_context).status === 'observed'
                    ? '已有画像'
                    : records(item.value_candidates).length
                      ? '有取值线索'
                      : '字段定义'}
                  <ArrowRight size={13} />
                </span>
              </KnowledgeArrival>
            ))}
          </div>
          {!filtered.length && <p className="aw-muted">没有匹配字段。</p>}
          <div className="aw-context-pager">
            <span>共 {filtered.length} 个字段</span>
            <div>
              <button aria-label="知识字段上一页" disabled={activePage === 1} onClick={() => setPage(activePage - 1)}>
                <ArrowLeft size={13} />
              </button>
              <span>
                {activePage} / {pages}
              </span>
              <button
                aria-label="知识字段下一页"
                disabled={activePage === pages}
                onClick={() => setPage(activePage + 1)}
              >
                <ArrowRight size={13} />
              </button>
            </div>
          </div>
        </>
      )}
    </section>
  );
}
