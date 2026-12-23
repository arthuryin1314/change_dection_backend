// Pass directly to Playwright page.evaluate in a preloaded page.
export function armClick({ selector, targetMs }) {
  const epochMs = () => performance.timeOrigin + performance.now()
  const state = { targetMs, armMs: epochMs() }
  window.a1Click = state
  setTimeout(() => {
    state.dispatchMs = epochMs()
    const button = document.querySelector(selector)
    if (!(button instanceof HTMLElement) || button.matches(':disabled') || !button.getClientRects().length) {
      state.error = 'target_unavailable'
      return
    }
    button.click()
  }, Math.max(0, targetMs - state.armMs))
  return state.armMs
}
