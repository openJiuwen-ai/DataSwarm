// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import { useLayoutEffect, useRef, type ReactNode } from 'react';
import { ProgressiveTextScope, useTextPresentation } from './ProgressiveText';

const shown = new Set<string>();

/** Animate each knowledge item on first delivery, preserving restored snapshots. */
export function KnowledgeArrival({
  identity,
  snapshot,
  className,
  delay = 0,
  onClick,
  children,
}: {
  identity: string;
  snapshot: unknown;
  className?: string;
  delay?: number;
  onClick?: () => void;
  children: ReactNode;
}) {
  const presentation = useTextPresentation(
    typeof snapshot === 'string' ? snapshot : JSON.stringify(snapshot),
    `knowledge:${identity}`,
  );
  const ref = useRef<HTMLDivElement & HTMLButtonElement>(null);
  const key = presentation.identity;
  useLayoutEffect(() => {
    const element = ref.current;
    const seen = shown.has(key);
    shown.add(key);
    if (shown.size > 1000) shown.delete(shown.values().next().value!);
    if (!element?.animate || seen || !presentation.enabled) return;
    const style = window.getComputedStyle(element);
    const animation = element.animate(
      [
        {
          height: '0px',
          minHeight: '0px',
          paddingTop: '0px',
          paddingBottom: '0px',
          marginTop: '0px',
          marginBottom: '0px',
          borderTopWidth: '0px',
          borderBottomWidth: '0px',
          opacity: 0,
          transform: 'translateY(12px)',
          overflow: 'hidden',
        },
        {
          height: `${element.getBoundingClientRect().height}px`,
          minHeight: '0px',
          paddingTop: style.paddingTop,
          paddingBottom: style.paddingBottom,
          marginTop: style.marginTop,
          marginBottom: style.marginBottom,
          borderTopWidth: style.borderTopWidth,
          borderBottomWidth: style.borderBottomWidth,
          opacity: 1,
          transform: 'translateY(0)',
          overflow: 'hidden',
        },
      ],
      { duration: 420, delay, fill: 'backwards', easing: 'cubic-bezier(.2,.7,.2,1)' },
    );
    return () => animation.cancel();
  }, [key, presentation.enabled, delay]);
  const Tag = onClick ? 'button' : 'div';
  return (
    <Tag ref={ref} className={className} onClick={onClick} data-knowledge-arrival={identity}>
      <ProgressiveTextScope identity={presentation.identity} enabled={presentation.enabled}>
        {children}
      </ProgressiveTextScope>
    </Tag>
  );
}
