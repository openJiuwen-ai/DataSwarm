// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import { createContext, useContext, useEffect, useRef, useState, type ReactNode } from 'react';

const TextScope = createContext<{ identity: string; enabled: boolean; baseline?: ReadonlySet<string> }>({
  identity: '',
  enabled: true,
});
const shown = new Map<string, number>();
function remember(key: string, count: number) {
  shown.delete(key);
  shown.set(key, count);
  if (shown.size > 500) shown.delete(shown.keys().next().value!);
}
export function ProgressiveTextScope({
  identity,
  enabled = true,
  baseline,
  children,
}: {
  identity: string;
  enabled?: boolean;
  baseline?: ReadonlySet<string>;
  children: ReactNode;
}) {
  return <TextScope.Provider value={{ identity, enabled, baseline }}>{children}</TextScope.Provider>;
}

export function useTextPresentation(text: string, itemKey = '') {
  const scope = useContext(TextScope);
  return { identity: `${scope.identity}:${itemKey}`, enabled: scope.enabled && !scope.baseline?.has(text) };
}

/** Reveal new text in fast batches, reserving its final layout to avoid scroll jumps. */
export function ProgressiveText({
  text,
  inline = false,
  itemKey = '',
  delayMs = 0,
}: {
  text: string;
  inline?: boolean;
  itemKey?: string;
  delayMs?: number;
}) {
  const scope = useContext(TextScope);
  const key = `${scope.identity}:${itemKey}:${text}`;
  const animate = scope.enabled && !scope.baseline?.has(text);
  const [state, setState] = useState({ key, count: shown.get(key) ?? 0 });
  const last = useRef({ text, count: state.count });
  const count =
    state.key === key ? state.count : (shown.get(key) ?? (text.startsWith(last.current.text) ? last.current.count : 0));
  useEffect(() => {
    let visible = shown.get(key) ?? (text.startsWith(last.current.text) ? last.current.count : 0);
    if (!animate || visible >= text.length) {
      remember(key, text.length);
      setState({ key, count: text.length });
      last.current = { text, count: text.length };
      return;
    }
    setState({ key, count: visible });
    // A short reveal stays perceptible; longer passages stream for up to 2.2s.
    // This product interaction intentionally does not follow the OS motion preference.
    const duration = Math.max(480, Math.min(2200, (text.length - visible) * 5));
    const initial = visible;
    const started = Date.now() + delayMs;
    const ownerWindow = window;
    const timer = ownerWindow.setInterval(() => {
      const progress = Math.max(0, Math.min(1, (Date.now() - started) / duration));
      visible = Math.min(text.length, initial + Math.ceil((text.length - initial) * progress));
      remember(key, visible);
      last.current = { text, count: visible };
      setState({ key, count: visible });
      if (visible === text.length) ownerWindow.clearInterval(timer);
    }, 24);
    return () => ownerWindow.clearInterval(timer);
  }, [key, text, animate, delayMs]);
  if (!animate || count >= text.length) return <>{text}</>;
  return (
    <span className={`aw-progressive-text${inline ? ' aw-progressive-text--inline' : ''}`} aria-label={text}>
      <span className="aw-text-reserve" aria-hidden="true">
        {text}
      </span>
      <span className="aw-text-visible" aria-hidden="true">
        {text.slice(0, count)}
      </span>
    </span>
  );
}
