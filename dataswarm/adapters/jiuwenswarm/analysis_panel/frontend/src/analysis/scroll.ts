// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
type Follow = { frame: number; window: Window; last: number };
const following = new WeakMap<HTMLElement, Follow>();

export function isFollowingBottom(element: HTMLElement): boolean {
  return following.has(element);
}

export function stopFollowingBottom(element: HTMLElement): void {
  const state = following.get(element);
  if (state) state.window.cancelAnimationFrame(state.frame);
  following.delete(element);
}

/** Follow a moving bottom with one animation, without restarting on every text update. */
export function followBottom(element: HTMLElement): void {
  if (following.has(element)) return;
  const owner = element.ownerDocument.defaultView;
  if (!owner) return;
  const state: Follow = { frame: 0, window: owner, last: owner.performance.now() };
  following.set(element, state);
  const step = (now: number) => {
    const target = Math.max(0, element.scrollHeight - element.clientHeight);
    const distance = target - element.scrollTop;
    if (distance <= 0.5) {
      element.scrollTop = target;
      following.delete(element);
      return;
    }
    const elapsed = Math.min(40, Math.max(1, now - state.last));
    state.last = now;
    element.scrollTop += distance * (1 - Math.exp(-elapsed / 70));
    state.frame = owner.requestAnimationFrame(step);
  };
  state.frame = owner.requestAnimationFrame(step);
}
