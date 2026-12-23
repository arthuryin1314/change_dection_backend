import { calibrationCriteria } from '../calibration/criteria.mjs'

const elapsed = (start, end) => start == null || end == null ? null : Math.round((end - start) * 1000) / 1000

export function businessRunFailures(report, accounts) {
  const failures = []
  for (const role of ['driver', 'server']) {
    const resources = report.resources[role]
    if (!resources?.complete) failures.push({ reason: 'resource_samples_missing', role })
    if (resources?.saturated) failures.push({ reason: 'resource_saturation', role })
  }
  for (const account of accounts) {
    const before = report.clocks[account]?.before?.best
    const after = report.clocks[account]?.after?.best
    for (const [phase, clock] of [['before', before], ['after', after]]) {
      if (!Number.isFinite(clock?.offsetMs) || !Number.isFinite(clock?.uncertaintyMs)) {
        failures.push({ reason: 'clock_sample_missing', account, phase })
      } else if (clock.uncertaintyMs > calibrationCriteria.maxClockUncertaintyMs) {
        failures.push({ reason: 'clock_uncertainty', account, phase, uncertaintyMs: clock.uncertaintyMs })
      }
    }
    const driftMs = Math.abs(before?.offsetMs - after?.offsetMs)
    if (driftMs > calibrationCriteria.maxServerClockDriftMs) failures.push({ reason: 'clock_drift', account, driftMs })
  }
  return failures
}

function summarizeServerSubmission(attempt, primary, serverEvents) {
  const { businessRequestId: submissionId } = attempt
  const events = serverEvents.filter(row => row.runId === attempt.runId && row.requestId === primary.id)
  const sameSubmission = row => row.account === attempt.account && row.submissionId === submissionId
  const accepted = events.filter(row => row.event === 'business_accepted' && row.kind === 'business_task')
  const published = events.filter(row => row.event === 'business_published' && row.kind === 'business_task')
  const completed = events.filter(row => row.event === 'internal_completed' && row.kind === 'internal_job')
  const businessResultId = accepted[0]?.businessResultId
  const matchedResult = Number.isSafeInteger(businessResultId) && businessResultId === primary.resultId
  const successfulJobIds = [...new Set(completed.filter(job => sameSubmission(job) && job.businessResultId === businessResultId &&
    job.jobStatus === 'SUCCEEDED' && job.source === 'CREATED' && /^[a-f0-9]{32}$/.test(job.jobId))
    .map(job => job.jobId))]
  const reasons = []
  if (primary.status !== 202) reasons.push('unexpected_receipt_status')
  if (accepted.length !== 1) reasons.push('acceptance_count')
  if (published.length !== 1) reasons.push('publication_count')
  if (accepted.length === 1 && (!sameSubmission(accepted[0]) || !matchedResult ||
      published.length === 1 && (!sameSubmission(published[0]) || published[0].businessResultId !== businessResultId))) {
    reasons.push('business_result_mismatch')
  }
  if (completed.length !== 2 || successfulJobIds.length !== 2) reasons.push('successful_job_count')
  return { requestId: primary.id, submissionId, status: primary.status, acceptedCount: accepted.length,
    publishedCount: published.length, completedJobCount: completed.length, successfulJobIds, reasons }
}

function requiredRequestIssues(attempt, serverCompleted) {
  return (attempt.required ?? []).flatMap(([method, path]) => {
    const observed = attempt.requests.filter(request => request.method === method && request.path === path)
    if (observed.length === 0) return [{ method, path, requestId: null, status: null,
      reason: 'missing_capture', serverCompleted: false }]

    const checks = observed.map(request => {
      const completed = serverCompleted?.has(request.id) ?? false
      let reason = null
      if (request.failure != null || request.status != null && (request.status < 200 || request.status >= 300)) {
        reason = 'request_failed'
      } else if (request.finishedEpochMs == null || request.status == null || request.captureError !== undefined ||
          serverCompleted !== null && !completed) {
        reason = 'missing_capture'
      } else if (request.expectedIdentity != null && request.expectedIdentity !== request.returnedIdentity) {
        reason = request.returnedIdentity == null ? 'missing_capture' : 'wrong_identity'
      }
      return { method, path, requestId: request.id, status: request.status, serverCompleted: completed, reason }
    })

    return checks.flatMap((check, index) => {
      if (check.reason === null) return []
      const recovery = checks.find((candidate, position) => position > index && candidate.reason === null)
      return [recovery === undefined ? check : { ...check, recoveredBy: recovery.requestId }]
    })
  })
}

export function summarizeAttempt(attempt, serverCompleted = null, serverEvents = []) {
  const primary = attempt.requests.find(request => request.primary)
  const identityIssue = attempt.requests.find(request => request.status >= 200 && request.status < 300 &&
    request.expectedIdentity != null && request.returnedIdentity !== request.expectedIdentity)
  const requestIssues = requiredRequestIssues(attempt, serverCompleted)
  let outcome = 'usable'
  let issue = null
  if (attempt.timedOut) {
    outcome = 'timeout'
    issue = { requestId: primary?.id, lateCompletionEpochMs: primary?.finishedEpochMs ?? null }
  } else if (primary?.finishedEpochMs == null || primary.status == null && primary.failure == null) {
    outcome = 'missing_capture'
    issue = { requestId: primary?.id ?? null, serverCompleted: serverCompleted?.has(primary?.id) ?? false }
  } else if (primary.failure != null || primary.status < 200 || primary.status >= 300) {
    outcome = 'request_failed'
    issue = { requestId: primary.id, status: primary.status, failure: primary.failure ?? null }
  } else if (identityIssue?.returnedIdentity != null) {
    outcome = 'wrong_identity'
    issue = { requestId: identityIssue.id, expected: identityIssue.expectedIdentity, returned: identityIssue.returnedIdentity }
  } else if (identityIssue !== undefined) {
    outcome = 'missing_capture'
    issue = { requestId: identityIssue.id, missingField: 'returnedIdentity', serverCompleted: serverCompleted?.has(identityIssue.id) ?? false }
  } else if (attempt.injection === undefined && !Number.isFinite(primary.sentEpochMs)) {
    outcome = 'missing_capture'
    issue = { requestId: primary.id, missingField: 'sentEpochMs', serverCompleted: serverCompleted?.has(primary.id) ?? false }
  } else if (attempt.clickedEpochMs == null || attempt.readyEpochMs == null || attempt.readyEpochMs < attempt.clickedEpochMs) {
    outcome = 'not_usable'
    issue = { requestId: primary.id }
  } else if (requestIssues.length > 0) {
    issue = requestIssues[0]
    outcome = issue.reason
  }
  const result = { ...attempt, outcome, issue, requestIssues, clickToReadyMs: elapsed(attempt.clickedEpochMs, attempt.readyEpochMs) }
  if (attempt.business === 'classification-submit' && primary?.status >= 200 && primary.status < 300) {
    const evidence = summarizeServerSubmission(attempt, primary, serverEvents)
    if (outcome === 'usable' && evidence.reasons.length > 0) return { ...result, outcome: 'submission_unverified', issue: evidence }
    return { ...result, serverSubmission: evidence }
  }
  return result
}

export function matchesBusinessOutcome(attempt, expectedOutcome) {
  const primary = attempt.requests.find(request => request.primary)
  return expectedOutcome === attempt.outcome && attempt.driverError === undefined &&
    (attempt.business !== 'history-missing' || attempt.issue?.serverCompleted === true) &&
    (attempt.business !== 'history-timeout' || attempt.issue?.lateCompletionEpochMs > attempt.clickedEpochMs + attempt.deadlineMs) &&
    (attempt.injection === undefined || primary?.serverResponse?.status === 200) &&
    (attempt.injection !== 'failed-response' || attempt.issue?.status === 503 && attempt.feedbackEpochMs != null) &&
    (attempt.injection !== 'wrong-identity' || attempt.injectedIdentity != null && attempt.issue?.returned === attempt.injectedIdentity)
}
