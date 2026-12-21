/** Hand a knowledge reference to the surrounding host chat when embedded in an iframe. */
export function requestChatHandoff(input: string): void {
  if (typeof window !== 'undefined' && window.parent && window.parent !== window) {
    window.parent.postMessage({ type: 'dataswarm:handoff-to-chat', input }, '*');
  }
}
