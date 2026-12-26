import { calibrationCriteria as criteria } from '../calibration/criteria.mjs'
import { summarizeAttempt } from './report.mjs'

const elapsed = (start, end) => Number.isFinite(start) && Number.isFinite(end) && end >= start
  ? Math.round((end - start) * 1000) / 1000 : null

const loginStageEvent = /^(account_lookup|account_record_lookup|pool_acquire|pool_connect|credential_verification_dispatch|credential_verification|session_creation|transaction_commit|catalog_query)_(started|finished|failed)$/

export function serverRequestTimings(rows) {
  const received = new Map()
  const completed = new Map()
  for (const row of rows) {
    const { requestId, event } = row
    const timestamp = row.serverMonotonicNs / 1e6
    if (event === 'request_received') {
      received.set(requestId, { timestamp, stages: [], activeStages: new Map() })
      continue
    }
    const request = received.get(requestId)
    if (event === 'response_sent') {
      completed.set(requestId, { receivedMonotonicMs: request?.timestamp, sentMonotonicMs: timestamp,
        httpStatus: row.httpStatus, stages: request?.stages ?? [] })
    }
    if (row.business !== 'login' || row.kind !== 'http' || request === undefined) continue
    const stageEvent = loginStageEvent.exec(event)
    if (stageEvent === null) continue
    const [, name, outcome] = stageEvent
    if (outcome === 'started') {
      const stage = { name, startedAfterReceiveMs: elapsed(request.timestamp, timestamp), durationMs: null, outcome }
      request.stages.push(stage)
      request.activeStages.set(name, { stage, timestamp })
    } else {
      const start = request.activeStages.get(name)
      if (start === undefined) continue
      request.activeStages.delete(name)
      start.stage.outcome = outcome
      start.stage.durationMs = Number.isFinite(row.durationNs) ? elapsed(0, row.durationNs / 1e6) : elapsed(start.timestamp, timestamp)
      if (Number.isFinite(row.threadCpuNs)) start.stage.threadCpuMs = elapsed(0, row.threadCpuNs / 1e6)
      if (row.pool !== undefined) start.stage.pool = row.pool
    }
  }
  return completed
}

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
  if (attempt.business === 'login' && verdict.outcome === 'usable') {
    const { loginRequests, documentRequests, requestSentEpochMs, sessionReceivedEpochMs,
      catalogReceivedEpochMs, catalogVisibleEpochMs } = attempt.loginMilestones
    const timeline = [attempt.clickedEpochMs, requestSentEpochMs, sessionReceivedEpochMs,
      catalogReceivedEpochMs, catalogVisibleEpochMs, attempt.readyEpochMs]
    if (loginRequests > 1 || documentRequests > 0) {
      verdict = { outcome: 'unexpected_repeat', issue: { reason: 'unexpected_repeat', loginRequests, documentRequests } }
    } else if (loginRequests !== 1 || !timeline.every(Number.isFinite)) {
      verdict = { outcome: 'missing_capture', issue: { reason: 'login_milestones_missing' } }
    } else if (timeline.some((timestamp, index) => index > 0 && timestamp < timeline[index - 1])) {
      verdict = { outcome: 'missing_capture', issue: { reason: 'login_milestones_out_of_order' } }
    }
  }
  const { outcome, issue } = verdict
  const loginEvidence = attempt.business === 'login' ? {
    loginDeadlineMet: outcome === 'usable' && attempt.readyEpochMs - attempt.clickedEpochMs <= 1000,
    loginServerRequests: attempt.requests.flatMap(({ id, method, path }) => {
      const timing = serverRequests.get(id)
      return timing === undefined ? [] : [{ requestId: id, method, path, ...timing }]
    }),
  } : {}
  return { ...attempt, outcome, issue, pageMs: outcome === 'usable' ? pageElapsedMs : null,
    apiMs: elapsed(primary?.sentEpochMs, primary?.finishedEpochMs),
    serverApiMs: elapsed(server?.receivedMonotonicMs, server?.sentMonotonicMs), ...loginEvidence }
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
    return sessions[index]?.target == null || !Number.isFinite(uncertainty) || uncertainty > criteria.maxClockUncertaintyMs
  })
}
