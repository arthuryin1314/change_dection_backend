import { calibrationCriteria } from './criteria.mjs'

function peakOverlap(intervals) {
  const endpoints = intervals.flatMap(([start, end]) => [[start, 1], [end, -1]])
  endpoints.sort(([timeA, deltaA], [timeB, deltaB]) => timeA - timeB || deltaA - deltaB)
  let active = 0
  let peak = 0
  for (const [, change] of endpoints) {
    active += change
    peak = Math.max(peak, active)
  }
  return peak
}

function uniqueSessionRow(rows, session) {
  const matched = rows.filter(row => row.session === session)
  return matched.length === 1 ? matched[0] : null
}

export function summarizeRound({
  sessions, targetMs, browsers, serverRows, serverClockBefore, serverClockAfter,
  preparationResources, driverResources, serverResources,
}) {
  const criteria = calibrationCriteria
  const rows = sessions.map(session => {
    const browser = uniqueSessionRow(browsers, session)
    const server = uniqueSessionRow(serverRows, session)
    const clock = browser?.clock
    const clickOffsetMs = Number.isFinite(browser?.clickMs) && clock
      ? browser.clickMs - clock.offsetMs - targetMs : null
    const ordered = browser && [browser.dispatchMs, browser.clickMs, browser.requestMs,
      browser.responseEndMs, browser.usableMs].every(Number.isFinite)
      && browser.dispatchMs <= browser.clickMs && browser.clickMs <= browser.requestMs
      && browser.requestMs < browser.responseEndMs && browser.responseEndMs <= browser.usableMs
    const complete = Boolean(ordered && browser.responseStatus === 200
      && browser.responseSession === session && browser.isolated && !browser.error
      && Number.isFinite(server?.waitMs) && server.receiveMs < server.replyMs)
    return {
      session, browser, server, complete, clickOffsetMs,
      overheadMs: complete ? browser.usableMs - browser.clickMs - server.waitMs : null,
    }
  })
  const clicks = rows.map(row => row.clickOffsetMs).filter(Number.isFinite)
  const clickSpreadMs = clicks.length ? Math.max(...clicks) - Math.min(...clicks) : null
  const browserPeak = peakOverlap(rows.filter(({ browser }) =>
    Number.isFinite(browser?.requestMs) && browser.responseEndMs > browser.requestMs && browser.clock,
  ).map(({ browser }) => [
    browser.requestMs - browser.clock.offsetMs, browser.responseEndMs - browser.clock.offsetMs,
  ]))
  const serverPeak = peakOverlap(serverRows.filter(row => row.replyMs > row.receiveMs)
    .map(row => [row.receiveMs, row.replyMs]))
  const overhead = rows.map(row => row.overheadMs).filter(Number.isFinite).sort((a, b) => a - b)
  const overheadP95Ms = overhead.length ? overhead[Math.ceil(overhead.length * 0.95) - 1] : null
  const maxOverheadMs = overhead.at(-1) ?? null
  const failures = []
  if (rows.some(row => !row.complete) || browsers.length !== sessions.length
    || serverRows.length !== sessions.length) failures.push('incomplete_or_mismatched_samples')
  if ([serverClockBefore, serverClockAfter, ...rows.map(row => row.browser?.clock)].some(clock =>
    !Number.isFinite(clock?.offsetMs) || !Number.isFinite(clock?.uncertaintyMs)
    || clock.uncertaintyMs > criteria.maxClockUncertaintyMs,
  ) || Math.abs(serverClockBefore.offsetMs - serverClockAfter.offsetMs) > criteria.maxServerClockDriftMs) {
    failures.push('clock_uncertainty_or_drift')
  }
  if (clicks.length !== sessions.length || Math.min(...clicks) < criteria.earliestClickMs
    || Math.max(...clicks) > criteria.latestClickMs || clickSpreadMs > criteria.maxClickSpreadMs) {
    failures.push('unsynchronized_clicks')
  }
  if (browserPeak !== sessions.length || serverPeak !== sessions.length) failures.push('peak_overlap_shortfall')
  if (serverRows.some(row => row.waitMs < criteria.minServiceWaitMs
    || row.waitMs > criteria.maxServiceWaitMs)) failures.push('fixed_delay_out_of_range')
  if (overhead.length !== sessions.length || overheadP95Ms > criteria.maxP95OverheadMs
    || maxOverheadMs > criteria.maxOverheadMs) failures.push('measurement_overhead')
  if (!driverResources.complete || !serverResources.complete) failures.push('incomplete_resource_samples')
  if (preparationResources.saturated) failures.push('driver_preparation_saturated')
  if (driverResources.saturated) failures.push('driver_saturated')
  if (serverResources.saturated) failures.push('control_server_saturated')
  return {
    status: failures.length ? 'unverified' : 'verified', failures,
    browserPeak, serverPeak, clickSpreadMs, overheadP95Ms, maxOverheadMs, rows,
  }
}
