// Pass directly to Playwright page.evaluate in a preloaded page.
export function armClick({ selector, targetMs, requireHitTarget = false }) {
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
    if (requireHitTarget) {
      const rect = button.getBoundingClientRect()
      const target = document.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2)
      if (!button.contains(target)) {
        state.error = 'target_obscured'
        return
      }
    }
    button.click()
  }, Math.max(0, targetMs - state.armMs))
  return state.armMs
}
