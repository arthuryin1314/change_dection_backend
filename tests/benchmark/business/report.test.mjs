import assert from 'node:assert/strict'
import test from 'node:test'
import { estimateClock } from '../browser.mjs'
import { businessRunFailures, matchesBusinessOutcome, summarizeAttempt } from './report.mjs'

test('a response that arrives after the deadline preserves the first timeout', () => {
  const attempt = summarizeAttempt({
    runId: 'test-58', account: 'u001', business: 'classification-submit', round: 1,
    clickedEpochMs: 100, readyEpochMs: 751, timedOut: true,
    requests: [{ id: 'test-58/u001/classification-submit/1/1', primary: true,
      sentEpochMs: 110, finishedEpochMs: 710, status: 202 }],
  })

  assert.equal(attempt.outcome, 'timeout')
  assert.equal(attempt.clickToReadyMs, 651)
  assert.deepEqual(attempt.issue, {
    requestId: 'test-58/u001/classification-submit/1/1', lateCompletionEpochMs: 710,
  })
})

test('clock records the offset interval and picks the most precise exchange', () => {
  const exchanges = [
    { browserSentEpochMs: 500, serverReceivedEpochMs: 557, serverSentEpochMs: 561, browserReceivedEpochMs: 520 },
    { browserSentEpochMs: 100, serverReceivedEpochMs: 152, serverSentEpochMs: 155, browserReceivedEpochMs: 110 },
  ]

  assert.deepEqual(estimateClock(exchanges).best, {
    ...exchanges[1], offsetMs: 48.5, uncertaintyMs: 3.5, lowerOffsetMs: 45, upperOffsetMs: 52,
  })
})

test('the server exchange without its sent timestamp cannot be chosen for clock alignment', () => {
  assert.equal(estimateClock([{
    browserSentEpochMs: 100, serverReceivedEpochMs: 151, serverSentEpochMs: null, browserReceivedEpochMs: 105,
  }]).best, null)
})

test('a completed backend response with no browser completion locates the capture gap', () => {
  const attempt = summarizeAttempt({
    clickedEpochMs: 100, readyEpochMs: 140,
    requests: [{ id: 'req-gap', primary: true, status: 200, finishedEpochMs: null }],
  }, new Set(['req-gap']))

  assert.equal(attempt.outcome, 'missing_capture')
  assert.deepEqual(attempt.issue, { requestId: 'req-gap', serverCompleted: true })
})

test('identity mismatch locates the returned number in its own request', () => {
  const attempt = summarizeAttempt({
    clickedEpochMs: 110, readyEpochMs: null,
    requests: [{ id: 'req-identity', primary: true, status: 200, finishedEpochMs: 120,
      expectedIdentity: '4', returnedIdentity: '19' }],
  })

  assert.equal(attempt.outcome, 'wrong_identity')
  assert.deepEqual(attempt.issue, { requestId: 'req-identity', expected: '4', returned: '19' })
})

test('a painted history image cannot hide an identity mismatch in the required detail response', () => {
  const primary = { id: 'png', primary: true, method: 'GET', path: '/api/identification-results/id/render',
    status: 200, sentEpochMs: 130, finishedEpochMs: 140 }
  const detail = { id: 'detail', method: 'GET', path: '/api/change-results/history/4',
    status: 200, finishedEpochMs: 125, expectedIdentity: '4' }
  const sample = { business: 'history-classification', clickedEpochMs: 110, readyEpochMs: 150,
    required: [[detail.method, detail.path], [primary.method, primary.path]],
    requests: [primary, { ...detail, returnedIdentity: '19' }] }

  const wrong = summarizeAttempt(sample)
  assert.equal(wrong.outcome, 'wrong_identity')
  assert.deepEqual(wrong.issue, { requestId: 'detail', expected: '4', returned: '19' })

  const missing = summarizeAttempt({ ...sample, requests: [primary, { ...detail, returnedIdentity: null }] })
  assert.equal(missing.outcome, 'missing_capture')
  assert.deepEqual(missing.issue, { requestId: 'detail', missingField: 'returnedIdentity', serverCompleted: false })
})

test('the wrong-identity exercise needs the exact number injected into the response', () => {
  const attempt = { business: 'history-wrong-id', outcome: 'wrong_identity', injection: 'wrong-identity',
    injectedIdentity: '1000004', requests: [{ id: 'detail', primary: true, serverResponse: { status: 200 } }],
    issue: { requestId: 'detail', expected: '4', returned: '19' } }

  assert.equal(matchesBusinessOutcome(attempt, 'wrong_identity'), false)
  assert.equal(matchesBusinessOutcome({ ...attempt, issue: { ...attempt.issue, returned: '1000004' } }, 'wrong_identity'), true)
})

test('a successful retry has its own round and leaves the first HTTP failure visible', () => {
  const first = { id: 'first', primary: true, status: 503, finishedEpochMs: 110 }
  const second = { id: 'second', primary: true, status: 200, sentEpochMs: 155, finishedEpochMs: 160 }
  const rounds = [
    summarizeAttempt({ business: 'history-classification', round: 1, requests: [first] }),
    summarizeAttempt({ business: 'history-classification', round: 2, requests: [second],
      clickedEpochMs: 150, readyEpochMs: 180 }),
  ]

  assert.deepEqual(rounds.map(({ round, outcome }) => [round, outcome]), [[1, 'request_failed'], [2, 'usable']])
  assert.deepEqual(rounds[0].issue, { requestId: 'first', status: 503, failure: null })
})

test('a working login is still missing a sample when its catalog response has no server match', () => {
  const attempt = summarizeAttempt({
    clickedEpochMs: 100, readyEpochMs: 150,
    required: [['POST', '/api/users/login'], ['GET', '/api/images']],
    requests: [
      { id: 'login', primary: true, method: 'POST', path: '/api/users/login', status: 200, sentEpochMs: 105, finishedEpochMs: 110 },
      { id: 'catalog', primary: false, method: 'GET', path: '/api/images', status: 200, finishedEpochMs: 130 },
    ],
  }, new Set(['login']))

  assert.equal(attempt.outcome, 'missing_capture')
  assert.deepEqual(attempt.requestIssues, [
    { method: 'GET', path: '/api/images', requestId: 'catalog', status: 200, serverCompleted: false, reason: 'missing_capture' },
  ])
})

test('a successful normal response with an unknown network send time is incomplete', () => {
  const attempt = summarizeAttempt({
    business: 'login', clickedEpochMs: 100, readyEpochMs: 150,
    requests: [{ id: 'req-no-send', primary: true, status: 200, sentEpochMs: null, finishedEpochMs: 130 }],
  }, new Set(['req-no-send']))

  assert.equal(attempt.outcome, 'missing_capture')
  assert.deepEqual(attempt.issue, { requestId: 'req-no-send', missingField: 'sentEpochMs', serverCompleted: true })
})

test('the run keeps the saturation and clock reasons even when all resource sampling completed', () => {
  const resources = { driver: { complete: true, saturated: true }, server: { complete: true, saturated: true } }
  const before = { best: { offsetMs: 1, uncertaintyMs: 2 } }
  const clocks = {
    u001: { before, after: { best: { offsetMs: 2, uncertaintyMs: 26 } } },
    u002: { before, after: { best: { offsetMs: 32, uncertaintyMs: 2 } } },
  }

  assert.deepEqual(businessRunFailures({ resources, clocks }, ['u001', 'u002']), [
    { reason: 'resource_saturation', role: 'driver' },
    { reason: 'resource_saturation', role: 'server' },
    { reason: 'clock_uncertainty', account: 'u001', phase: 'after', uncertaintyMs: 26 },
    { reason: 'clock_drift', account: 'u002', driftMs: 31 },
  ])
  assert.deepEqual(businessRunFailures({ resources: {
    driver: { complete: true, saturated: false }, server: { complete: true, saturated: false },
  }, clocks: { u001: { before, after: before }, u002: { before, after: before } } }, ['u001', 'u002']), [])
})

test('a new submission needs its own acceptance, publication, and two distinct successful jobs', () => {
  const requestId = 'run-58/u001/classification-submit/1/1'
  const submissionId = '225dfccc-f059-4ba7-9e57-f2e2658062c6'
  const seed = { runId: 'run-58', account: 'u001', requestId, submissionId, businessResultId: 2 }
  const accepted = { ...seed, event: 'business_accepted', kind: 'business_task' }
  const published = { ...seed, event: 'business_published', kind: 'business_task' }
  const firstJob = { ...seed, event: 'internal_completed', kind: 'internal_job', source: 'CREATED',
    jobStatus: 'SUCCEEDED', jobId: '162ac133e8b4434780f007737db59400' }
  const secondJob = { ...firstJob, jobId: 'f6c2fb6f0d594a5b915c0bc11a3348f5' }
  const response = { id: requestId, primary: true, status: 202, expectedIdentity: submissionId,
    returnedIdentity: submissionId, resultId: 2, sentEpochMs: 110, finishedEpochMs: 130 }
  const attempt = { runId: seed.runId, account: seed.account, business: 'classification-submit',
    clickedEpochMs: 100, readyEpochMs: 150, businessRequestId: submissionId, requests: [response] }
  const finished = new Set([requestId])

  const verified = summarizeAttempt(attempt, finished, [accepted, published, firstJob, secondJob])
  assert.equal(verified.outcome, 'usable')
  assert.deepEqual(verified.serverSubmission.successfulJobIds, [firstJob.jobId, secondJob.jobId])

  const reused = summarizeAttempt({ ...attempt, requests: [{ ...response, status: 200 }] }, finished, [])
  assert.equal(reused.outcome, 'submission_unverified')
  assert.deepEqual(reused.issue.reasons, ['unexpected_receipt_status', 'acceptance_count', 'publication_count', 'successful_job_count'])

  const duplicate = summarizeAttempt(attempt, finished, [accepted, accepted, published, firstJob, firstJob])
  assert.deepEqual(duplicate.issue.reasons, ['acceptance_count', 'successful_job_count'])

  const otherSubmission = summarizeAttempt(attempt, finished, [accepted, published, firstJob,
    { ...secondJob, submissionId: '2720e8eb-ddf4-4f40-92d3-30248b77af62' }])
  assert.deepEqual(otherSubmission.issue.reasons, ['successful_job_count'])

  const pollPath = `/api/change-results/${submissionId}`
  const poll = { method: 'GET', path: pollPath, expectedIdentity: submissionId, finishedEpochMs: 145 }
  const polled = summarizeAttempt({ ...attempt, required: [['GET', pollPath]], requests: [
    response,
    { ...poll, id: 'poll-failed', status: 503 },
    { ...poll, id: 'poll-missed', status: 200, returnedIdentity: submissionId, finishedEpochMs: null },
    { ...poll, id: 'poll-success', status: 200, returnedIdentity: submissionId },
  ] }, new Set([requestId, 'poll-failed', 'poll-missed', 'poll-success']), [accepted, published, firstJob, secondJob])

  assert.equal(polled.outcome, 'request_failed')
  assert.deepEqual(polled.serverSubmission.reasons, [])
  assert.deepEqual(polled.requestIssues.map(({ requestId, reason, recoveredBy }) => [requestId, reason, recoveredBy]), [
    ['poll-failed', 'request_failed', 'poll-success'],
    ['poll-missed', 'missing_capture', 'poll-success'],
  ])

  const mismatched = summarizeAttempt({ ...attempt, required: [['GET', pollPath]], requests: [response,
    { ...poll, id: 'poll-wrong', status: 200, returnedIdentity: 'other-submission' },
    { ...poll, id: 'poll-success', status: 200, returnedIdentity: submissionId },
  ] }, new Set([requestId, 'poll-wrong', 'poll-success']), [accepted, published, firstJob, secondJob])
  assert.equal(mismatched.outcome, 'wrong_identity')
  assert.equal(mismatched.issue.requestId, 'poll-wrong')
  assert.equal(mismatched.requestIssues[0].recoveredBy, 'poll-success')
})
