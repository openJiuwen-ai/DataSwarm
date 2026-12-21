// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import { useEffect, useState } from 'react';
import { ArrowLeft, ArrowRight, Database, Search } from 'lucide-react';
import { browseSemantic, type FieldContext, type BrowseResponse, type FieldResponse } from './api';
import { ProfileView } from './ProfileView';

interface TableItem {
  id: string;
  label: string;
  name: string;
  source_name: string;
  field_count: number;
}
interface ProfileColumn {
  id: string;
  label: string;
  name: string;
  data_type: string;
  context: FieldContext;
}
interface HistorySql {
  sql: string;
  origin: 'analysis' | 'verified';
  question: string;
  purpose: string;
  at: string;
}
interface HistorySqlResponse {
  items: HistorySql[];
  total: number;
  page: number;
  page_size: number;
}
interface TableProfile {
  table: TableItem & { row_count: number | null; row_count_estimated: boolean; snapshot_id: string };
  overview: {
    field_count: number;
    observed_fields: number;
    protected_fields: number;
    missing_fields: number;
    sample_rows: number | null;
    population_scope?: string;
  };
  items: ProfileColumn[];
  total: number;
  page: number;
  page_size: number;
}
export function TableProfiles({
  source,
  refresh,
  initialField = '',
  workspace = '',
  onSources,
}: {
  source: string;
  refresh: number;
  initialField?: string;
  workspace?: string;
  onSources?: (sources: BrowseResponse['sources']) => void;
}) {
  const [tables, setTables] = useState<TableItem[]>([]);
  const [tableId, setTableId] = useState('');
  const [tableQuery, setTableQuery] = useState('');
  const [tablePage, setTablePage] = useState(1);
  const [tableTotal, setTableTotal] = useState(0);
  const [query, setQuery] = useState('');
  const [page, setPage] = useState(1);
  const [profile, setProfile] = useState<TableProfile | null>(null);
  const [historySql, setHistorySql] = useState<HistorySql[]>([]);
  const [historyPage, setHistoryPage] = useState(1);
  const [historyTotal, setHistoryTotal] = useState(0);
  const [column, setColumn] = useState<ProfileColumn | null>(null);
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(false);
  useEffect(() => {
    if (!initialField) return;
    const controller = new AbortController();
    void browseSemantic<FieldResponse>(
      { view: 'profile', field_id: initialField, source_id: source },
      controller.signal,
      workspace,
    )
      .then((result) => {
        if (result.field.table_id) setTableId(result.field.table_id);
      })
      .catch((reason) => {
        if (!controller.signal.aborted) setError(String(reason.message));
      });
    return () => controller.abort();
  }, [initialField, source, workspace]);
  useEffect(() => {
    const controller = new AbortController();
    const timer = setTimeout(
      () =>
        void browseSemantic<Omit<BrowseResponse, 'items'> & { items: TableItem[] }>(
          { view: 'tables', source_id: source, q: tableQuery, page: tablePage, page_size: 40 },
          controller.signal,
          workspace,
        )
          .then((result) => {
            setTables(result.items);
            onSources?.(result.sources || []);
            setTableTotal(result.total);
            setTableId((current) => current || result.items[0]?.id || '');
          })
          .catch((reason) => {
            if (!controller.signal.aborted) setError(String(reason.message));
          }),
      200,
    );
    return () => {
      clearTimeout(timer);
      controller.abort();
    };
  }, [source, refresh, tableQuery, tablePage, workspace, onSources]);
  useEffect(() => {
    setTableId('');
    setProfile(null);
    setColumn(null);
    setPage(1);
  }, [source]);
  useEffect(() => {
    if (!tableId) return;
    const controller = new AbortController();
    setLoading(true);
    setError('');
    const timer = setTimeout(
      () =>
        void browseSemantic<TableProfile>(
          { view: 'table-profile', source_id: source, table_id: tableId, q: query, page, page_size: 20 },
          controller.signal,
          workspace,
        )
          .then((result) => {
            setProfile(result);
            setColumn((current) =>
              current && result.items.some((item) => item.id === current.id)
                ? result.items.find((item) => item.id === current.id)!
                : result.items.find((item) => item.id === initialField) || null,
            );
          })
          .catch((reason) => {
            if (!controller.signal.aborted) setError(String(reason.message));
          })
          .finally(() => {
            if (!controller.signal.aborted) setLoading(false);
          }),
      200,
    );
    return () => {
      clearTimeout(timer);
      controller.abort();
    };
  }, [source, tableId, query, page, refresh, initialField, workspace]);
  useEffect(() => {
    setHistoryPage(1);
  }, [tableId]);
  useEffect(() => {
    if (!tableId) return;
    const controller = new AbortController();
    void browseSemantic<HistorySqlResponse>(
      { view: 'history-sql', source_id: source, table_id: tableId, page: historyPage, page_size: 3 },
      controller.signal,
      workspace,
    )
      .then((result) => {
        setHistorySql(result.items);
        setHistoryTotal(result.total);
      })
      .catch((reason) => {
        if (!controller.signal.aborted) setError(String(reason.message));
      });
    return () => controller.abort();
  }, [source, tableId, historyPage, refresh, workspace]);
  return (
    <div className="sb-table-layout">
      <section className="sb-main">
        <div className="sb-field-picker">
          <label className="sb-search">
            <Search size={14} />
            <input
              placeholder="搜索数据表…"
              value={tableQuery}
              onChange={(event) => {
                setTableQuery(event.target.value);
                setTablePage(1);
              }}
            />
          </label>
          <select
            aria-label="画像数据表"
            value={tableId}
            onChange={(event) => {
              setTableId(event.target.value);
              setColumn(null);
              setPage(1);
              setQuery('');
            }}
          >
            {tables.map((table) => (
              <option value={table.id} key={table.id}>
                {table.source_name} / {table.label}
              </option>
            ))}
          </select>
          {tableTotal > 40 && (
            <div className="sb-pager">
              <button disabled={tablePage === 1} onClick={() => setTablePage((value) => value - 1)}>
                上一组
              </button>
              <span>
                {tablePage}/{Math.ceil(tableTotal / 40)}
              </span>
              <button disabled={tablePage * 40 >= tableTotal} onClick={() => setTablePage((value) => value + 1)}>
                下一组
              </button>
            </div>
          )}
        </div>
        {error && (
          <div className="sb-error" role="alert">
            {error}
          </div>
        )}
        <div className="sb-main-scroll" aria-busy={loading}>
          {profile ? (
            <>
              <div className="sb-section-heading">
                <div>
                  <span className="sb-eyebrow">表级数据画像</span>
                  <h2>{profile.table.label}</h2>
                  <p className="sb-muted">
                    {profile.table.source_name} · {profile.table.name}
                  </p>
                </div>
                <Database size={24} />
              </div>
              <div className="sb-stats">
                <div>
                  <label>已记录行数</label>
                  <b>{profile.table.row_count ?? '未记录'}</b>
                  <small>{profile.table.row_count_estimated ? '估算值' : '采集时记录'}</small>
                </div>
                <div>
                  <label>字段数量</label>
                  <b>{profile.overview.field_count}</b>
                  <small>{profile.overview.protected_fields} 个受保护</small>
                </div>
                <div>
                  <label>已有画像</label>
                  <b>
                    {profile.overview.observed_fields}/{profile.overview.field_count}
                  </b>
                  <small>{profile.overview.missing_fields} 个暂无观测</small>
                </div>
              </div>
              <div className="sb-scope">
                <strong>这张表的采集范围</strong>
                <p>
                  观测数量：{profile.overview.sample_rows ?? '未记录'} ·{' '}
                  {profile.overview.population_scope === 'full'
                    ? '全量'
                    : profile.overview.population_scope
                      ? '有限观测'
                      : '范围未记录'}
                </p>
                <p>
                  先看表的整体可用情况，再点击字段查看分布、缺失和范围。不同字段的采集情况分别记录，不合成为没有依据的质量评分。
                </p>
              </div>
              <div className="sb-history">
                <h3>历史 SQL</h3>
                <p className="sb-muted">这张表在分析任务与指标验证中执行过的 SQL，仅作记录展示，不会执行。</p>
                {historySql.map((item, index) => (
                  <div className="sb-history-item" key={index}>
                    <div className="sb-between">
                      <span className="sb-badge">{item.origin === 'verified' ? '指标验证' : '分析执行'}</span>
                      <small>{item.question || item.purpose || item.at}</small>
                    </div>
                    <pre>{item.sql}</pre>
                  </div>
                ))}
                {!historySql.length && <p className="sb-muted">这张表还没有历史 SQL 记录。</p>}
                {historyTotal > 3 && (
                  <div className="sb-pager">
                    <button disabled={historyPage === 1} onClick={() => setHistoryPage(historyPage - 1)}>
                      上一页
                    </button>
                    <span>
                      {historyPage}/{Math.ceil(historyTotal / 3)}
                    </span>
                    <button disabled={historyPage * 3 >= historyTotal} onClick={() => setHistoryPage(historyPage + 1)}>
                      下一页
                    </button>
                  </div>
                )}
              </div>
              <div className="sb-between">
                <h3>字段质量与概况</h3>
                <label className="sb-search">
                  <Search size={13} />
                  <input
                    aria-label="搜索画像字段"
                    placeholder="搜索字段…"
                    value={query}
                    onChange={(event) => {
                      setQuery(event.target.value);
                      setPage(1);
                    }}
                  />
                </label>
              </div>
              <div className="sb-columns">
                <div className="sb-column-row sb-column-head">
                  <span>字段</span>
                  <span>类型</span>
                  <span>缺失率</span>
                  <span>不同值</span>
                  <span>状态</span>
                </div>
                {profile.items.map((item) => (
                  <button
                    className={`sb-column-row${column?.id === item.id ? ' active' : ''}`}
                    key={item.id}
                    onClick={() => setColumn(item)}
                  >
                    <span>
                      <b>{item.label}</b>
                      <small>{item.name}</small>
                    </span>
                    <span>{item.data_type}</span>
                    <span>
                      {item.context.profile?.null_ratio == null
                        ? '—'
                        : `${(item.context.profile.null_ratio * 100).toFixed(1)}%`}
                    </span>
                    <span>{item.context.profile?.distinct_count ?? '—'}</span>
                    <span>
                      {item.context.status === 'protected'
                        ? '受保护'
                        : item.context.status === 'observed'
                          ? '已观测'
                          : item.context.profile?.collection_status === 'failed'
                            ? '采集失败'
                            : '未采集'}
                    </span>
                  </button>
                ))}
              </div>
              {!profile.items.length && <p className="sb-empty">没有匹配字段。</p>}
            </>
          ) : (
            <p className="sb-empty">{loading ? '正在读取表画像…' : '请选择数据表查看画像。'}</p>
          )}
        </div>
        {profile && (
          <footer className="sb-pagination">
            <span>共 {profile.total} 个字段</span>
            <div className="sb-pager">
              <button aria-label="字段上一页" disabled={profile.page === 1} onClick={() => setPage(profile.page - 1)}>
                <ArrowLeft size={13} />
              </button>
              <span>
                {profile.page}/{Math.max(1, Math.ceil(profile.total / 20))}
              </span>
              <button
                aria-label="字段下一页"
                disabled={profile.page * 20 >= profile.total}
                onClick={() => setPage(profile.page + 1)}
              >
                <ArrowRight size={13} />
              </button>
            </div>
          </footer>
        )}
      </section>
      <aside className="sb-detail sb-column-detail">
        {column ? (
          <>
            <span className="sb-badge">字段画像</span>
            <h2>{column.label}</h2>
            <p>
              {column.name} · {column.data_type}
            </p>
            <ProfileView context={column.context} />
          </>
        ) : (
          <>
            <span className="sb-badge">字段详情</span>
            <h2>先看表，再看字段。</h2>
            <p>点击左侧任意字段，查看它的观测分布、缺失情况、数值范围和采样边界。</p>
            <div className="sb-scope">字段取值回答“数据里有哪些值、代表什么”；这里回答“数据的分布和完整情况如何”。</div>
          </>
        )}
      </aside>
    </div>
  );
}
