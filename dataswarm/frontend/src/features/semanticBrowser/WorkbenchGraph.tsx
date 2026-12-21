// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import { useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode, type RefObject } from 'react';
import { Table2 } from 'lucide-react';
import {
  ReactFlow,
  Controls,
  MarkerType,
  Position,
  applyNodeChanges,
  useReactFlow,
  useStore,
  type Edge,
  type Node,
  type NodeChange,
  type Connection,
} from '@xyflow/react';
import '@xyflow/react/dist/style.css';
import type { BusinessEdge, BusinessItem, BusinessView, PhysicalTable } from './workbenchApi';
import { EMPTY_PHYSICAL_LAYER, gridPosition, knowledgeKinds, type PhysicalLayer } from './workbenchModel';
import { WorkbenchKindIcon } from './WorkbenchKindIcon';

const KNOWLEDGE_NODE_WIDTH = 230;
const TABLE_NODE_WIDTH = 250;
const TABLE_HEAD_HEIGHT = 34;
const TABLE_ROW_HEIGHT = 26;
/** 数据表节点里，被绑定的列之后最多再列出多少个未绑定的列。 */
const TABLE_FREE_ROWS = 5;
/** 数据表排成一列的最大高度，超过后另起一列，避免整张图被拉得过高。 */
const TABLE_COLUMN_HEIGHT = 760;

function FitBusinessGraph({ items, tables }: { items: BusinessItem[]; tables: PhysicalTable[] }) {
  const { fitView } = useReactFlow();
  const measured = useStore(
    (state) =>
      items.length > 0 &&
      [...items.map((item) => item.id), ...tables.map((table) => table.id)].every((id) => {
        const node = state.nodeLookup.get(id);
        return (node?.measured.width || 0) > 0 && (node?.measured.height || 0) > 0;
      }),
  );
  const width = useStore((state) => state.width);
  const height = useStore((state) => state.height);
  const previous = useRef<{ items: BusinessItem[]; tables: PhysicalTable[]; width: number; height: number }>();
  useEffect(() => {
    if (!measured || width <= 0 || height <= 0) return;
    if (
      previous.current?.items === items &&
      previous.current.tables === tables &&
      previous.current.width === width &&
      previous.current.height === height
    )
      return;
    previous.current = { items, tables, width, height };
    void fitView({ padding: 0.22, maxZoom: 1 });
  }, [items, tables, measured, width, height, fitView]);
  return null;
}

type TableColumn = PhysicalTable['columns'][number];

/** 信息框在画布上的位置：贴左或贴右，以及上沿和最大高度。 */
export interface GraphInfoPosition {
  side: 'left' | 'right';
  top: number;
  maxHeight?: number;
}

/** 画布在窗口里可见的高度：窗口较矮时画布底部会落到可见范围之外，信息框要避开这部分。 */
function useVisibleCanvasHeight(canvas: RefObject<HTMLDivElement | null>): number {
  const [visible, setVisible] = useState(Number.POSITIVE_INFINITY);
  useLayoutEffect(() => {
    const element = canvas.current;
    const update = () => {
      const rect = element?.getBoundingClientRect();
      setVisible(rect ? Math.max(0, Math.min(rect.bottom, window.innerHeight) - rect.top) : Number.POSITIVE_INFINITY);
    };
    update();
    window.addEventListener('resize', update);
    // 用捕获阶段监听，工作区内部的滚动容器滚动时也能收到
    window.addEventListener('scroll', update, true);
    return () => {
      window.removeEventListener('resize', update);
      window.removeEventListener('scroll', update, true);
    };
  }, [canvas]);
  return visible;
}

/**
 * 信息框跟随被选中的节点：节点在画布左半边时信息框贴右，反之贴左，因此不会遮住它说明的节点；
 * 平移和缩放时跟着移动。节点还没有尺寸时退回到右上角。
 */
function GraphInfoAnchor({
  anchor,
  render,
  visibleHeight,
}: {
  anchor: string;
  render: (position: GraphInfoPosition) => ReactNode;
  visibleHeight: number;
}) {
  const transform = useStore((state) => state.transform);
  const node = useStore((state) => state.nodeLookup.get(anchor));
  const width = useStore((state) => state.width);
  const height = useStore((state) => state.height);
  if (!node?.measured.width || !node.measured.height) return <>{render({ side: 'right', top: 12 })}</>;
  const centerX = (node.position.x + node.measured.width / 2) * transform[2] + transform[0];
  const centerY = (node.position.y + node.measured.height / 2) * transform[2] + transform[1];
  // 只使用画布的可见部分，窗口底部被挡住时信息框仍然完整可见
  const limit = Math.max(0, Math.min(height, visibleHeight));
  const top = Math.max(12, Math.min(centerY - 50, limit - 220));
  return (
    <>
      {render({
        side: centerX < width / 2 ? 'right' : 'left',
        top,
        maxHeight: Math.max(120, limit - top - 12),
      })}
    </>
  );
}

/** 数据表节点显示的列：被绑定的列排在前面，其后只再列出少量未绑定的列。 */
function tableRows(table: PhysicalTable, bound: Set<string>) {
  const boundRows = table.columns.filter((column) => bound.has(column.id)).map((column) => ({ column, bound: true }));
  const free = table.columns
    .filter((column) => !bound.has(column.id))
    .slice(0, TABLE_FREE_ROWS)
    .map((column) => ({ column, bound: false }));
  return {
    rows: [...boundRows, ...free],
    hidden: table.columns.length - boundRows.length - free.length,
  };
}

/** 数据表节点：表头加列清单。被当前范围的知识绑定的列排在前面并带标记，与焦点节点相关的列高亮。 */
function TableNodeBody({
  table,
  rows,
  hidden,
  hot,
}: {
  table: PhysicalTable;
  rows: { column: TableColumn; bound: boolean }[];
  hidden: number;
  hot: Set<string>;
}) {
  return (
    <div className="ow-graph-table">
      <div className="ow-graph-table-head">
        <Table2 size={14} />
        <strong title={table.name}>{table.label}</strong>
        <small>{table.source_name}</small>
      </div>
      {rows.map(({ column, bound }) => (
        <div
          key={column.id}
          className={`ow-graph-column${bound ? ' ow-bound' : ''}${hot.has(column.id) ? ' ow-hot' : ''}`}
        >
          <span title={column.name}>{column.name}</span>
          <small>{column.data_type}</small>
        </div>
      ))}
      {hidden > 0 && <div className="ow-graph-column ow-graph-column-more">还有 {hidden} 列未显示</div>}
    </div>
  );
}

export function WorkbenchGraph({
  items,
  edges,
  layout,
  onSelect,
  onEdge,
  onPositions,
  onConnect,
  onDismiss,
  focus,
  physical = EMPTY_PHYSICAL_LAYER,
  info,
}: {
  items: BusinessItem[];
  edges: BusinessEdge[];
  layout: BusinessView['positions'];
  onSelect: (id: string) => void;
  onEdge: (edge: BusinessEdge) => void;
  onPositions: (positions: BusinessView['positions']) => void;
  onConnect: (connection: Connection) => void;
  onDismiss?: () => void;
  focus?: string;
  physical?: PhysicalLayer;
  /** 点选节点后显示的信息框；关系图按被选中的节点算出它的位置。 */
  info?: (position: GraphInfoPosition) => ReactNode;
}) {
  // Rows bound by the selected node light up inside the table nodes. Hovering only emphasizes
  // lines, because rebuilding nodes while one is being dragged would interrupt the drag.
  const hot = useMemo(
    () =>
      new Set(
        physical.bindings
          .filter((binding) => binding.source === focus || binding.target === focus)
          .flatMap((binding) => binding.columns),
      ),
    [physical, focus],
  );
  const initial = useMemo(() => {
    const knowledge: Node[] = items.map((item, index): Node => ({
      id: item.id,
      position: layout[item.id] || gridPosition(index),
      data: {
        label: (
          <div className="ow-graph-label">
            <WorkbenchKindIcon kind={item.kind} />
            <div className="ow-graph-copy">
              <strong title={item.label}>{item.label}</strong>
              <small>{knowledgeKinds[item.kind]}</small>
            </div>
          </div>
        ),
      },
      sourcePosition: Position.Right,
      targetPosition: Position.Left,
      className: `ow-flow-node ow-kind-${item.kind} ${focus === item.id ? 'ow-focused' : ''}`,
      style: { width: KNOWLEDGE_NODE_WIDTH },
    }));
    // Data tables sit to the right of the knowledge grid in one or more columns of limited
    // height, so every binding line reads left to right: knowledge first, physical table second.
    const left = Math.max(0, ...knowledge.map((node) => node.position.x)) + KNOWLEDGE_NODE_WIDTH + 110;
    let columnLeft = left;
    let top = 0;
    const tables: Node[] = physical.tables.map((table): Node => {
      const bound = new Set(
        physical.bindings.filter((binding) => binding.target === table.id).flatMap((binding) => binding.columns),
      );
      const { rows, hidden } = tableRows(table, bound);
      const height = TABLE_HEAD_HEIGHT + (rows.length + (hidden ? 1 : 0)) * TABLE_ROW_HEIGHT + 12;
      if (top > 0 && top + height > TABLE_COLUMN_HEIGHT) {
        columnLeft += TABLE_NODE_WIDTH + 40;
        top = 0;
      }
      const node: Node = {
        id: table.id,
        position: { x: columnLeft, y: top },
        data: { label: <TableNodeBody table={table} rows={rows} hidden={hidden} hot={hot} /> },
        targetPosition: Position.Left,
        className: `ow-flow-node ow-table-node${focus === table.id ? ' ow-focused' : ''}`,
        style: { width: TABLE_NODE_WIDTH, height },
        draggable: false,
        connectable: false,
      };
      top += height + 28;
      return node;
    });
    return [...knowledge, ...tables];
  }, [items, layout, focus, physical, hot]);
  const [nodes, setNodes] = useState(initial);
  const [hovered, setHovered] = useState('');
  const canvas = useRef<HTMLDivElement>(null);
  const visibleCanvasHeight = useVisibleCanvasHeight(canvas);
  const highlighted = hovered || focus;
  const activeNode =
    items.some((item) => item.id === highlighted) || physical.tables.some((table) => table.id === highlighted)
      ? highlighted
      : undefined;
  useEffect(() => setNodes(initial), [initial]);
  const physicalIds = useMemo(() => new Set(physical.tables.map((table) => table.id)), [physical]);
  // Manually authored relations are drawn in the action color; both kinds carry an
  // arrowhead because a line can run right-to-left once nodes have been rearranged.
  // Bindings to data tables are dashed lines without an arrowhead: they state where knowledge
  // is anchored in the physical layer, not a directed relation.
  const links = useMemo<Edge[]>(
    () => [
      ...edges.map((edge) => {
        const color = edge.editable ? 'var(--color-action-primary)' : 'var(--color-border-strong)';
        const related = edge.source === activeNode || edge.target === activeNode;
        return {
          ...edge,
          type: 'smoothstep',
          label: edge.label,
          style: { stroke: color, strokeWidth: related ? 2.5 : 1.5, opacity: activeNode && !related ? 0.3 : 1 },
          labelStyle: { fill: 'var(--color-text-secondary)', fontSize: 11 },
          labelBgStyle: { fill: 'var(--color-surface-card)' },
          markerEnd: { type: MarkerType.ArrowClosed, width: 14, height: 14, color },
        };
      }),
      ...physical.bindings.map((binding) => {
        const related = binding.source === activeNode || binding.target === activeNode;
        return {
          id: `binding:${binding.id}`,
          source: binding.source,
          target: binding.target,
          type: 'smoothstep',
          label: related
            ? `${binding.label}${binding.columns.length ? ` · ${binding.columns.length} 列` : '整表'}`
            : undefined,
          style: {
            stroke: 'var(--color-text-meta)',
            strokeWidth: related ? 2.5 : 1.4,
            strokeDasharray: '7 5',
            opacity: activeNode && !related ? 0.25 : 0.85,
          },
          labelStyle: { fill: 'var(--color-text-secondary)', fontSize: 11 },
          labelBgStyle: { fill: 'var(--color-surface-card)' },
        };
      }),
    ],
    [edges, physical, activeNode],
  );
  if (!items.length) return <div className="ow-empty">当前范围没有匹配知识。可清除筛选或调整视图成员。</div>;
  return (
    <div className="ow-canvas" aria-label="业务知识关系图" ref={canvas}>
      <ReactFlow
        nodes={nodes}
        edges={links}
        fitView
        fitViewOptions={{ padding: 0.22 }}
        minZoom={0.05}
        maxZoom={1.8}
        onNodesChange={(changes: NodeChange[]) => setNodes((current) => applyNodeChanges(changes, current))}
        onNodeClick={(_, node) => onSelect(node.id)}
        onNodeMouseEnter={(_, node) => setHovered(node.id)}
        onNodeMouseLeave={() => setHovered('')}
        onPaneClick={onDismiss}
        onEdgeClick={(_, edge) => {
          // A binding line stands for its knowledge, so selecting it opens that knowledge.
          const binding = physical.bindings.find((entry) => `binding:${entry.id}` === edge.id);
          if (binding) onSelect(binding.source);
          const original = edges.find((item) => item.id === edge.id);
          if (original) onEdge(original);
        }}
        onNodeDragStop={(_, node) => onPositions({ [node.id]: node.position })}
        nodesConnectable
        onConnect={onConnect}
        isValidConnection={(connection) =>
          !!connection.source &&
          !!connection.target &&
          connection.source !== connection.target &&
          !physicalIds.has(connection.source) &&
          !physicalIds.has(connection.target)
        }
        connectionRadius={30}
        deleteKeyCode={null}
      >
        <FitBusinessGraph items={items} tables={physical.tables} />
        <Controls showInteractive={false} />
        {focus && info ? <GraphInfoAnchor anchor={focus} render={info} visibleHeight={visibleCanvasHeight} /> : null}
      </ReactFlow>
    </div>
  );
}
