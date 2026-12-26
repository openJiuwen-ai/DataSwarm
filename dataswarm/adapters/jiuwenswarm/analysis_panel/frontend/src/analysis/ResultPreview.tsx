// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import { useLayoutEffect, useRef, type ReactNode } from 'react';
import { ProgressiveText, ProgressiveTextScope, useTextPresentation } from './ProgressiveText';
import { readable } from './workbenchModel';

const revealedRows = new Set<string>();

function PreviewRow({
  identity,
  signature,
  delay,
  header = false,
  children,
}: {
  identity: string;
  signature: string;
  delay: number;
  header?: boolean;
  children: ReactNode;
}) {
  const presentation = useTextPresentation(signature, identity);
  const row = useRef<HTMLTableRowElement>(null);
  const key = `${presentation.identity}:${signature}`;
  useLayoutEffect(() => {
    const element = row.current;
    const seen = revealedRows.has(key);
    revealedRows.add(key);
    if (revealedRows.size > 1000) revealedRows.delete(revealedRows.values().next().value!);
    if (!presentation.enabled || seen || !element?.animate) return;
    const animation = element.animate(
      [
        { opacity: 0, transform: 'translateY(8px)' },
        { opacity: 1, transform: 'translateY(0)' },
      ],
      { duration: 320, delay, fill: 'backwards', easing: 'cubic-bezier(.2,.7,.2,1)' },
    );
    return () => animation.cancel();
  }, [key, presentation.enabled, delay]);
  return (
    <tr ref={row} data-preview-row={header ? 'header' : 'data'}>
      <ProgressiveTextScope identity={presentation.identity} enabled={presentation.enabled}>
        {children}
      </ProgressiveTextScope>
    </tr>
  );
}

/** Keep final table geometry while newly delivered cells reveal in reading order. */
export function ResultPreview({ rows, identity }: { rows: Record<string, unknown>[]; identity: string }) {
  const columns = Object.keys(rows[0] || {}).slice(0, 6);
  const headerPresentation = useTextPresentation(JSON.stringify(rows), `${identity}:table`);
  return (
    <div className="aw-preview">
      <table>
        <thead>
          <ProgressiveTextScope identity={headerPresentation.identity} enabled={headerPresentation.enabled}>
            <PreviewRow identity="header" signature={JSON.stringify(columns)} delay={0} header>
              {columns.map((column, index) => (
                <th key={column}>
                  <ProgressiveText text={column} inline itemKey={column} delayMs={index * 45} />
                </th>
              ))}
            </PreviewRow>
          </ProgressiveTextScope>
        </thead>
        <tbody>
          {rows.slice(0, 8).map((row, rowIndex) => (
            <PreviewRow
              key={rowIndex}
              identity={`${identity}:row:${rowIndex}`}
              signature={JSON.stringify(row)}
              delay={160 + rowIndex * 140}
            >
              {columns.map((column, columnIndex) => (
                <td key={column}>
                  <ProgressiveText
                    text={readable(row[column])}
                    inline
                    itemKey={column}
                    delayMs={160 + rowIndex * 140 + columnIndex * 45}
                  />
                </td>
              ))}
            </PreviewRow>
          ))}
        </tbody>
      </table>
      <small>已保存结果预览 · 最多展示 8 行，完整行数以结果记录为准。</small>
    </div>
  );
}
