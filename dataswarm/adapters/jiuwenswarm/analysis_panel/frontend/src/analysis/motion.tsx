// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import { useId, useLayoutEffect, useRef, useState, type ReactNode, type RefObject } from 'react';
import { followBottom, isFollowingBottom, stopFollowingBottom } from './scroll';
const shownNodes = new Set<string>();

/** Follow appended details only while the reader stays at the bottom of this view. */
export function useWorkbenchBottomFollow(ref: RefObject<HTMLElement>, identity: string, enabled = true) {
  useLayoutEffect(() => {
    const element = ref.current;
    const content = element?.firstElementChild;
    if (!enabled || !element || !content) return;
    let pinned = element.scrollHeight - element.clientHeight - element.scrollTop < 40;
    let height = element.scrollHeight;
    const onScroll = () => {
      if (!isFollowingBottom(element)) pinned = element.scrollHeight - element.clientHeight - element.scrollTop < 40;
    };
    const interrupt = () => {
      stopFollowingBottom(element);
      pinned = false;
    };
    const onWheel = (event: WheelEvent) => {
      if (event.deltaY < 0) interrupt();
    };
    const onKey = (event: KeyboardEvent) => {
      if (['ArrowUp', 'PageUp', 'Home'].includes(event.key)) interrupt();
    };
    const update = () => {
      const next = element.scrollHeight;
      if (next > height && pinned) followBottom(element);
      height = next;
    };
    const resize = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(update);
    const mutation = new window.MutationObserver(update);
    resize?.observe(content);
    mutation.observe(content, { childList: true, subtree: true, characterData: true });
    element.addEventListener('scroll', onScroll, { passive: true });
    element.addEventListener('wheel', onWheel, { passive: true });
    element.addEventListener('pointerdown', interrupt);
    element.addEventListener('touchstart', interrupt, { passive: true });
    element.addEventListener('keydown', onKey);
    return () => {
      stopFollowingBottom(element);
      resize?.disconnect();
      mutation.disconnect();
      element.removeEventListener('scroll', onScroll);
      element.removeEventListener('wheel', onWheel);
      element.removeEventListener('pointerdown', interrupt);
      element.removeEventListener('touchstart', interrupt);
      element.removeEventListener('keydown', onKey);
    };
  }, [ref, identity, enabled]);
}

// These workbench interactions always use the product's motion, independent of OS preferences.
export function motionAllowed(element: HTMLElement): boolean {
  return typeof element.animate === 'function' && !element.closest('[data-aw-motion="static"]');
}

/** Restored content stays still; only boxes added after that snapshot slide in. */
export function useAddedContentMotion(ref: RefObject<HTMLElement>, enabled: boolean, identity: string) {
  useLayoutEffect(() => {
    const root = ref.current;
    if (!root || !enabled) return;
    const selector = '.aw-item,.aw-task-list>button,.aw-checkpoint,.aw-report-delivery,.aw-context-column';
    const known = new WeakSet<Element>(root.querySelectorAll(selector));
    const animations = new Set<Animation>();
    const observer = new window.MutationObserver(() => {
      root.querySelectorAll<HTMLElement>(selector).forEach((element) => {
        if (known.has(element) || element.hasAttribute('data-knowledge-arrival')) return;
        known.add(element);
        if (!motionAllowed(element)) return;
        const animation = element.animate([{ transform: 'translateY(12px)' }, { transform: 'translateY(0)' }], {
          duration: 300,
          easing: 'cubic-bezier(.2,.7,.2,1)',
        });
        animations.add(animation);
        animation.onfinish = () => animations.delete(animation);
      });
    });
    observer.observe(root, { childList: true, subtree: true });
    return () => {
      observer.disconnect();
      animations.forEach((animation) => animation.cancel());
    };
  }, [ref, enabled, identity]);
}

/** Mount detail text when opened so its reveal does not finish while hidden. */
export function WorkbenchDetails({ title, children }: { title: ReactNode; children: ReactNode }) {
  const [open, setOpen] = useState(false);
  const id = useId();
  return (
    <div className="aw-item">
      <button className="aw-details-toggle" aria-expanded={open} aria-controls={id} onClick={() => setOpen(!open)}>
        <span>{title}</span>
        <span aria-hidden="true">{open ? '−' : '+'}</span>
      </button>
      <AnimatedDisclosure open={open} id={id}>
        {children}
      </AnimatedDisclosure>
    </div>
  );
}

/** Animate a changed view without keying/remounting the whole scroll container. */
export function useContentMotion<T extends HTMLElement>(ref: RefObject<T>, identity: string, resetScroll = false) {
  const previous = useRef(identity);
  useLayoutEffect(() => {
    const element = ref.current;
    if (!element || previous.current === identity) return;
    previous.current = identity;
    if (resetScroll) element.scrollTop = 0;
    if (!motionAllowed(element)) return;
    const animation = element.animate([{ transform: 'translateY(10px)' }, { transform: 'translateY(0)' }], {
      duration: 260,
      easing: 'cubic-bezier(.2,.7,.2,1)',
    });
    return () => animation.cancel();
  }, [ref, identity, resetScroll]);
}

export function useArrivalMotion(ref: RefObject<HTMLElement>, visible: boolean) {
  const arrived = useRef(false);
  useLayoutEffect(() => {
    const element = ref.current;
    if (!visible || !element || arrived.current) return;
    arrived.current = true;
    if (!motionAllowed(element)) return;
    const computed = window.getComputedStyle(element);
    const height = element.getBoundingClientRect().height;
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
          transform: 'translateY(14px)',
          overflow: 'hidden',
        },
        {
          height: `${height}px`,
          minHeight: '0px',
          paddingTop: computed.paddingTop,
          paddingBottom: computed.paddingBottom,
          marginTop: computed.marginTop,
          marginBottom: computed.marginBottom,
          borderTopWidth: computed.borderTopWidth,
          borderBottomWidth: computed.borderBottomWidth,
          opacity: 1,
          transform: 'translateY(0)',
          overflow: 'hidden',
        },
      ],
      { duration: 420, easing: 'cubic-bezier(.2,.7,.2,1)' },
    );
    return () => animation.cancel();
  }, [ref, visible]);
}

/** Keep closing content alive until the measured height/opacity transition ends. */
export function AnimatedDisclosure({ open, id, children }: { open: boolean; id: string; children: ReactNode }) {
  const [present, setPresent] = useState(open);
  const container = useRef<HTMLDivElement>(null);
  const interruptedHeight = useRef<number | null>(null);
  useLayoutEffect(() => {
    if (open && !present) setPresent(true);
  }, [open, present]);
  useLayoutEffect(() => {
    const element = container.current;
    if (!element) return;
    if (!motionAllowed(element)) {
      if (!open) setPresent(false);
      return;
    }
    const height = element.scrollHeight;
    const startHeight = interruptedHeight.current;
    interruptedHeight.current = null;
    const animation = element.animate(
      open
        ? [
            { height: `${startHeight ?? 0}px`, opacity: startHeight ? 1 : 0 },
            { height: `${height}px`, opacity: 1 },
          ]
        : [
            { height: `${element.getBoundingClientRect().height}px`, opacity: 1 },
            { height: '0px', opacity: 0 },
          ],
      { duration: open ? 240 : 180, easing: 'cubic-bezier(.2,.7,.2,1)' },
    );
    animation.onfinish = () => {
      interruptedHeight.current = null;
      if (!open) setPresent(false);
    };
    return () => {
      if (animation.playState === 'running') interruptedHeight.current = element.getBoundingClientRect().height;
      animation.cancel();
    };
  }, [open, present]);
  return present ? (
    <div
      ref={container}
      id={id}
      className="aw-disclosure"
      aria-hidden={!open}
      style={{ overflow: 'hidden', pointerEvents: open ? undefined : 'none' }}
    >
      {children}
    </div>
  ) : null;
}

/** Preserve DOM nodes and interpolate their previous positions when a DAG grows. */
export function useNodeLayoutMotion(ref: RefObject<HTMLElement>, revision: string, identity: string) {
  const positions = useRef(new Map<string, { left: number; top: number }>());
  useLayoutEffect(() => {
    const root = ref.current;
    if (!root) return;
    const animations: Animation[] = [];
    const next = new Map<string, { left: number; top: number }>();
    const bounds = root.getBoundingClientRect();
    root.querySelectorAll<HTMLElement>('[data-motion-id]').forEach((element) => {
      const id = element.dataset.motionId || '';
      const key = `${identity}:${id}`;
      const seen = shownNodes.has(key);
      shownNodes.add(key);
      if (shownNodes.size > 1000) shownNodes.delete(shownNodes.values().next().value!);
      const rect = element.getBoundingClientRect();
      const current = { left: rect.left - bounds.left, top: rect.top - bounds.top };
      next.set(id, current);
      if (!motionAllowed(element)) return;
      const previous = positions.current.get(id);
      if (previous) {
        const dx = previous.left - current.left,
          dy = previous.top - current.top;
        if (Math.abs(dx) + Math.abs(dy) > 1)
          animations.push(
            element.animate([{ transform: `translate(${dx}px,${dy}px)` }, { transform: 'translate(0,0)' }], {
              duration: 240,
              easing: 'cubic-bezier(.2,.7,.2,1)',
            }),
          );
      } else if (!seen && (positions.current.size || !root.closest('[data-aw-initial="restored"]')))
        animations.push(
          element.animate(
            [
              { opacity: 0, transform: 'translateY(6px)' },
              { opacity: 1, transform: 'translateY(0)' },
            ],
            { duration: 200, easing: 'ease-out' },
          ),
        );
    });
    positions.current = next;
    return () => animations.forEach((animation) => animation.cancel());
  }, [ref, revision, identity]);
}
