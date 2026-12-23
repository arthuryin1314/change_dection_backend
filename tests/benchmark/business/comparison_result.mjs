import { calibrationCriteria as criteria } from '../calibration/criteria.mjs'
import { summarizeAttempt } from './report.mjs'

const elapsed = (start, end) => Number.isFinite(start) && Number.isFinite(end) && end >= start
  ? Math.round((end - start) * 1000) / 1000 : null

export function comparisonAttempt(attempt, detailed, serverRequests = new Map()) {
  const pageElapsedMs = elapsed(attempt.clickedEpochMs, attempt.readyEpochMs)
  const primary = attempt.requests.find(request => request.primary)
  const server = serverRequests.get(primary?.id)
  let verdict = { outcome: 'usable', issue: null }
  if (attempt.timedOut) verdict = { outcome: 'timeout', issue: attempt.issue }
  else if (attempt.issue !== undefined) verdict = { outcome: attempt.issue.reason, issue: attempt.issue }
  else if (pageElapsedMs === null) verdict = { outcome: 'missing_capture', issue: { reason: 'page_endpoint_missing' } }
  else if (detailed) {
    let requests = attempt.requests
    if (attempt.businessRequestId !== undefined) {
      const statusPath = `/api/change-results/${attempt.businessRequestId}`
      const decidingQuery = requests.find(request => request.method === 'GET' && request.path === statusPath)
      requests = requests.filter(request => request.method !== 'GET' || request.path !== statusPath || request === decidingQuery)
    }
    verdict = summarizeAttempt({ ...attempt, requests }, serverRequests)
  }
  const { outcome, issue } = verdict
  return { ...attempt, outcome, issue, pageMs: outcome === 'usable' ? pageElapsedMs : null,
    apiMs: elapsed(primary?.sentEpochMs, primary?.finishedEpochMs),
    serverApiMs: elapsed(server?.receivedMonotonicMs, server?.sentMonotonicMs) }
}

export function clickTiming(targetEpochMs, attempts) {
  const offsets = attempts.map(sample => sample.clickOffsetMs).filter(Number.isFinite)
  const missing = attempts.length - offsets.length
  const outsideWindow = offsets.filter(ms => ms < criteria.earliestClickMs || ms > criteria.latestClickMs).length
  const spreadMs = offsets.length === 0 ? null : Math.max(...offsets) - Math.min(...offsets)
  return { targetEpochMs, spreadMs, missing, outsideWindow,
    verified: missing === 0 && outsideWindow === 0 && spreadMs !== null && spreadMs <= criteria.maxClickSpreadMs }
}

export function unpreparedAccounts(accounts, sessions, clocks) {
  return accounts.filter((account, index) => {
    const uncertainty = clocks[account]?.before.best?.uncertaintyMs
    return sessions[index]?.target === undefined || !Number.isFinite(uncertainty) || uncertainty > criteria.maxClockUncertaintyMs
  })
}
