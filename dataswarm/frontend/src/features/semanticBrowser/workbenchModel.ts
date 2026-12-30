// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import type { BusinessItem, EntityStructure, PhysicalTable, WorkbenchData } from './workbenchApi';

export const knowledgeKinds: Record<string, string> = {
  entity: '实体',
  term: '术语',
  metric: '指标',
  rule: '规则',
  mapping: '值映射',
  example: '分析示例',
};
export const dataTypes = { string: '文本', number: '数值', datetime: '时间', boolean: '布尔' };
export function entityOf(item: BusinessItem): EntityStructure {
  return item.details.entity || { id: item.id, revision: 0, properties: [], mapping: {} };
}
/** 知识状态在界面上的叫法。 */
export function statusName(item: BusinessItem): string {
  const status = item.details.status;
  return status === 'candidate' || status === 'approved' ? '待完善' : status === 'outdated' ? '需更新' : '已启用';
}
export function businessGraph(data: WorkbenchData, viewId: string, query = '', kind = '') {
  const view = data.views.find((entry) => entry.id === viewId);
  const members = viewId ? new Set(view?.members || []) : null;
  const needle = query.trim().toLocaleLowerCase();
  const items = data.items.filter(
    (item) =>
      (!members || members.has(item.id)) &&
      (!kind || item.kind === kind) &&
      (!needle || `${item.label} ${item.description}`.toLocaleLowerCase().includes(needle)),
  );
  const ids = new Set(items.map((item) => item.id));
  return { items, edges: data.edges.filter((edge) => ids.has(edge.source) && ids.has(edge.target)) };
}
export function switchMapping(structure: EntityStructure, table?: PhysicalTable): EntityStructure {
  return {
    ...structure,
    mapping: table
      ? {
          table_id: table.id,
          source_id: table.source_id,
          snapshot_id: table.snapshot_id,
          binding_generation: table.binding_generation,
          identity_column_id: '',
          grain: '',
          evidence: '',
        }
      : {},
    properties: structure.properties.map((property) => ({ ...property, column_id: '' })),
  };
}

type Spot = { x: number; y: number };
const GRID_COLUMNS = 3;
const NODE_STEP = { x: 400, y: 190 };

export function gridPosition(index: number): Spot {
  return { x: (index % GRID_COLUMNS) * NODE_STEP.x, y: Math.floor(index / GRID_COLUMNS) * NODE_STEP.y };
}

/** 字段的显示名：注释和字段名相同时不重复显示。 */
export function columnLabel(column: { name: string; label?: string }): string {
  return column.label && column.label !== column.name ? `${column.name} · ${column.label}` : column.name;
}

/**
 * 图中每个节点的落点：拖动过的位置优先，其次是视图里保存的位置。
 * 没有位置记录的节点按目录顺序落网格，筛选不会让其余节点挪位；
 * 视图里已经保存了一部分位置时，其余节点排到已保存节点的下方，不与它们重叠。
 */
export function graphPositions(
  items: BusinessItem[],
  catalogIds: string[],
  saved: Record<string, Spot>,
  dragged: Record<string, Spot>,
): Record<string, Spot> {
  const placed: Record<string, Spot> = {};
  for (const item of items) {
    const spot = dragged[item.id] || saved[item.id];
    if (spot) placed[item.id] = spot;
  }
  const anchored = items.filter((item) => saved[item.id]);
  const loose = items.filter((item) => !placed[item.id]);
  const floor = anchored.length ? Math.max(...anchored.map((item) => saved[item.id].y)) + NODE_STEP.y : 0;
  loose.forEach((item, index) => {
    const slot = anchored.length ? index : Math.max(catalogIds.indexOf(item.id), 0);
    const spot = gridPosition(slot);
    placed[item.id] = { x: spot.x, y: spot.y + floor };
  });
  return placed;
}

export const kindOrder: Record<string, number> = {
  entity: 0,
  term: 1,
  metric: 2,
  rule: 3,
  mapping: 4,
  example: 5,
};

/**
 * 结构化过滤条件的规则值。按 JSON 读取（数字、带引号的文本、数组），
 * 不是 JSON 时按原样当作文本；IN / NOT IN 可以直接写逗号分隔的多个值。
 */
export function parseRuleValue(raw: string, operator: string): unknown {
  const text = raw.trim();
  const list = operator === 'IN' || operator === 'NOT IN';
  if (list && !text.startsWith('[')) {
    return text
      .split(/[,，]/)
      .map((part) => part.trim())
      .filter(Boolean);
  }
  try {
    return JSON.parse(text);
  } catch {
    return text;
  }
}

/** 规则和值映射的概况：给人看的几句话，替代原始定义。 */
export function describeKnowledge(item: BusinessItem, data: WorkbenchData): { name: string; values: string[] }[] {
  const payload = (item.details.payload || {}) as Record<string, unknown>;
  const scope = (item.details.scope || {}) as Record<string, unknown>;
  const knowledgeName = (ref: string) =>
    data.items.find((entry) => entry.id === ref || `term:${ref}` === entry.id || `metric:${ref}` === entry.id)?.label ||
    ref;
  const columnName = (ref: string) => {
    const column = data.tables.flatMap((table) => table.columns).find((entry) => entry.id === ref);
    return column ? columnLabel(column) : ref;
  };
  const facts: { name: string; values: string[] }[] = [];
  if (item.kind === 'rule') {
    const filter = payload.mode === 'fixed_filter';
    facts.push({ name: '使用方式', values: [filter ? '结构化过滤条件' : '业务说明'] });
    if (filter) {
      const value = payload.value;
      const shown = Array.isArray(value) ? value.join('、') : String(value ?? '');
      facts.push({ name: '过滤条件', values: [`${columnName(String(payload.field))} ${payload.operator} ${shown}`] });
    }
  } else {
    const fields = (payload.field_refs || (payload.field ? [payload.field] : [])) as string[];
    facts.push({ name: '对应字段', values: [fields.map(columnName).join('、') || '未选择字段'] });
    facts.push({
      name: '值含义',
      values: ((payload.entries || []) as { code: unknown; label: string }[]).map(
        (entry) => `${String(entry.code)} → ${entry.label}`,
      ),
    });
  }
  const targets = [
    ...((scope.term_ids as string[] | undefined) || []).map((ref) => `term:${ref}`),
    ...((scope.metric_keys as string[] | undefined) || []).map((ref) => `metric:${ref}`),
  ].map(knowledgeName);
  const columns = ((scope.column_ids as string[] | undefined) || []).map(columnName);
  // A value mapping without named targets applies to exactly the fields it lists.
  const range =
    scope.workspace_wide === true
      ? '整个工作空间'
      : targets.length
        ? targets.join('、')
        : columns.length
          ? '仅适用于所列字段'
          : '尚未指定';
  facts.push({ name: '适用范围', values: [range] });
  if (columns.length) facts.push({ name: '适用字段', values: [columns.join('、')] });
  return facts;
}

const metricTypeNames: Record<string, string> = { atomic: '原子', derived: '派生', ratio: '比率' };
const timeGrainNames: Record<string, string> = {
  hour: '时',
  day: '日',
  week: '周',
  month: '月',
  quarter: '季',
  year: '年',
};
const additivityNames: Record<string, string> = { additive: '可累加', non_additive: '不可累加' };
/** 数组里的非空值转成文本；不是数组时视为没有内容。 */
function stringList(value: unknown): string[] {
  return Array.isArray(value) ? value.filter((entry) => entry !== null && entry !== undefined).map(String) : [];
}

/**
 * 指标定义的概况：类型、单位、时间口径和分析维度按名称列出，计算表达式与依赖指标
 * 单独返回，原始定义留给需要时展开。定义里引用的表字段（如 orders.amount）能对应
 * 到当前物理列时显示列的名称。
 */
export function describeMetric(item: BusinessItem, data: WorkbenchData) {
  const definition = (item.details.definition || {}) as Record<string, unknown>;
  const strings = stringList;
  const field = (ref: string) => {
    // 列编号在字段引用前用点号或冒号分隔（…orders.amount / col:orders.amount）；
    // 编号必须真的以这个引用结尾，只看分隔符位置会把长度相近的其他列认错
    const attached = (id: string) => {
      if (!id.endsWith(ref) || id.length <= ref.length) return false;
      const head = id.slice(0, -ref.length);
      return head.endsWith('.') || head.endsWith(':');
    };
    const column = data.tables
      .flatMap((table) => table.columns)
      .find((entry) => entry.id === ref || attached(entry.id));
    return column ? columnLabel(column) : ref;
  };
  const facts: { name: string; values: string[] }[] = [];
  const add = (name: string, values: string[]) => {
    if (values.length) facts.push({ name, values });
  };
  const additivity = (definition.additivity || {}) as Record<string, unknown>;
  add(
    '指标类型',
    strings([definition.metric_type]).map((type) => metricTypeNames[type] || type),
  );
  add('单位', strings([definition.unit]));
  add('数据类型', strings([definition.datatype]));
  add('别名', strings(definition.synonyms));
  add('时间维度', strings([definition.time_dimension]).map(field));
  add(
    '时间粒度',
    strings(definition.time_grains).map((grain) => timeGrainNames[grain] || grain),
  );
  add('允许维度', strings(definition.allowed_dimensions).map(field));
  add('时区', strings([definition.timezone]));
  if (definition.metric_type === 'ratio') {
    add(
      '零分母策略',
      strings([definition.zero_denominator]).map((value) => (value === 'null' ? 'NULLIF(分母, 0)' : '不处理')),
    );
  }
  add(
    '累加性',
    (['dimensions', 'time'] as const)
      .filter((key) => additivity[key])
      .map(
        (key) =>
          `${key === 'dimensions' ? '维度' : '时间'}：${additivityNames[String(additivity[key])] || String(additivity[key])}`,
      ),
  );
  const expression = (definition.expression || {}) as { resolved_dialect?: string; dialects?: Record<string, string> };
  const dialect = expression.resolved_dialect || Object.keys(expression.dialects || {})[0] || '';
  return {
    facts,
    expression: { dialect, sql: expression.dialects?.[dialect] || '' },
    dependencies: strings(definition.dependencies).map((key) => ({
      id: `metric:${key}`,
      label: data.items.find((entry) => entry.id === `metric:${key}`)?.label || key,
    })),
  };
}

/** 一条知识与一张物理表的绑定：连线画在两者之间，columns 是其中绑定的列。 */
export interface PhysicalBinding {
  id: string;
  source: string;
  target: string;
  columns: string[];
  label: string;
}
export interface PhysicalLayer {
  tables: PhysicalTable[];
  bindings: PhysicalBinding[];
}
const bindingLabels: Record<string, string> = { entity: '映射', term: '来源', metric: '引用' };
/** 没有可显示的物理绑定时共用的空结果。 */
export const EMPTY_PHYSICAL_LAYER: PhysicalLayer = { tables: [], bindings: [] };

/** 指标定义里引用的表字段（如 orders.amount）：表达式里的字段、时间字段、维度和固定过滤条件。 */
function metricFieldRefs(definition: Record<string, unknown>): string[] {
  const parsed = ((definition.expression || {}) as { parsed?: { fields?: unknown } }).parsed;
  const filters = Array.isArray(definition.fixed_filters) ? definition.fixed_filters : [];
  return [
    ...stringList(parsed?.fields),
    ...stringList([definition.time_dimension]),
    ...stringList(definition.allowed_dimensions),
    ...filters.flatMap((filter) => stringList([(filter as Record<string, unknown> | null)?.field])),
  ];
}

/**
 * 关系图的物理绑定层：列出当前显示的知识绑定到的数据表，并给出每条绑定连线。
 * 术语、规则和值映射的绑定来自适用范围，实体来自表列映射，指标来自定义里引用的字段；
 * 只保留当前物理表里仍然存在的表和列，失效的引用不画线。
 */
export function physicalLayer(items: BusinessItem[], data: WorkbenchData): PhysicalLayer {
  const tables = new Map(data.tables.map((table) => [table.id, table]));
  const columnTable = new Map(
    data.tables.flatMap((table) => table.columns.map((column) => [column.id, table.id] as const)),
  );
  const columnByRef = new Map<string, string>();
  for (const table of data.tables) {
    for (const column of table.columns) {
      columnByRef.set(column.id, column.id);
      for (const owner of new Set([table.name, table.label])) {
        if (owner) columnByRef.set(`${owner}.${column.name}`, column.id);
      }
    }
  }
  const bindings: PhysicalBinding[] = [];
  for (const item of items) {
    const scope = (item.details.scope || {}) as Record<string, unknown>;
    const payload = (item.details.payload || {}) as Record<string, unknown>;
    const entity = item.details.entity;
    const columns = new Set<string>();
    const boundTables = new Set<string>();
    const addRef = (ref: string) => {
      const column = columnByRef.get(ref);
      if (column) columns.add(column);
      else if (tables.has(ref)) boundTables.add(ref);
    };
    for (const ref of stringList(scope.column_ids)) if (columnTable.has(ref)) columns.add(ref);
    for (const ref of stringList(scope.table_ids)) boundTables.add(ref);
    for (const association of (scope.physical_associations || []) as {
      target_kind?: string;
      target_id?: string;
    }[]) {
      if (association?.target_kind === 'column' && association.target_id) addRef(association.target_id);
      if (association?.target_kind === 'table' && association.target_id) boundTables.add(association.target_id);
    }
    [...stringList(payload.field_refs), ...stringList([payload.field])].forEach(addRef);
    if (entity) {
      if (entity.mapping?.table_id) boundTables.add(entity.mapping.table_id);
      for (const property of entity.properties || []) if (property.column_id) addRef(property.column_id);
    }
    if (item.kind === 'metric') {
      metricFieldRefs((item.details.definition || {}) as Record<string, unknown>).forEach(addRef);
    }
    const byTable = new Map<string, string[]>();
    for (const column of columns) {
      const table = columnTable.get(column);
      if (!table) continue; // 这一列已不在当前物理表里
      byTable.set(table, [...(byTable.get(table) || []), column]);
    }
    for (const table of boundTables) {
      if (tables.has(table) && !byTable.has(table)) byTable.set(table, []);
    }
    for (const [target, bound] of byTable) {
      bindings.push({
        id: `${item.id}|physical|${target}`,
        source: item.id,
        target,
        columns: bound,
        label: bindingLabels[item.kind] || '适用',
      });
    }
  }
  if (!bindings.length) return EMPTY_PHYSICAL_LAYER;
  return {
    tables: [...new Set(bindings.map((binding) => binding.target))].map((id) => tables.get(id) as PhysicalTable),
    bindings,
  };
}

/**
 * 工作台首载的初始选中：深链 focus 命中列表时定位该条目；focus 不在列表里
 * （链接来自历史版本、指向草稿中已删除的知识）时置空并带回缺失标记——由界面
 * 显式说明「不在当前草稿」，不静默换成列表第一项（那会让跳转显示成别的知识）；
 * 无 focus 时保持选中第一项的既有惯例。
 */
export function resolveInitialSelection(ids: readonly string[], focus: string): { selected: string; missingFocus: string } {
  if (!focus) return { selected: ids[0] || '', missingFocus: '' };
  if (ids.includes(focus)) return { selected: focus, missingFocus: '' };
  return { selected: '', missingFocus: focus };
}
