import assert from 'node:assert/strict'
import test from 'node:test'
import { comparisonAttempt, clickTiming, serverRequestTimings, unpreparedAccounts } from './comparison_result.mjs'

test('a closed-detail sample retains the trusted click and its page endpoint', () => {
  const sample = comparisonAttempt({ clickedEpochMs: 1000, readyEpochMs: 1342, requests: [] }, false)
  assert.deepEqual([sample.outcome, sample.pageMs, sample.apiMs, sample.serverApiMs], ['usable', 342, null, null])
})

test('late readiness is preserved without changing the first timeout', () => {
  const sample = comparisonAttempt({ clickedEpochMs: 1000, readyEpochMs: 2200, timedOut: true, requests: [] }, false)
  assert.deepEqual([sample.outcome, sample.readyEpochMs, sample.pageMs], ['timeout', 2200, null])
})

test('login acceptance uses each employee’s actionable endpoint and keeps correlated server stages', () => {
  const stages = [{ name: 'catalog_query', startedAfterReceiveMs: 7, durationMs: 14, outcome: 'finished' }]
  const timing = { receivedMonotonicMs: 221, sentMonotonicMs: 243, httpStatus: 200, stages }
  const attempt = { business: 'login', clickedEpochMs: 1000, readyEpochMs: 2001,
    loginMilestones: { loginRequests: 1, documentRequests: 0, requestSentEpochMs: 1010, sessionReceivedEpochMs: 1200,
      catalogReceivedEpochMs: 1500, catalogVisibleEpochMs: 1750 },
    requests: [{ id: 'catalog', method: 'GET', path: '/api/images' }] }
  const sample = comparisonAttempt(attempt, false, new Map([['catalog', timing]]))

  assert.equal(sample.outcome, 'usable')
  assert.equal(sample.loginDeadlineMet, false)
  assert.deepEqual(sample.loginServerRequests, [{ requestId: 'catalog', method: 'GET', path: '/api/images', ...timing }])
  assert.equal(comparisonAttempt({ ...attempt, readyEpochMs: 2000 }, false).loginDeadlineMet, true)
  assert.equal(comparisonAttempt({ ...attempt, readyEpochMs: 2000.0001 }, false).loginDeadlineMet, false)
  const retried = comparisonAttempt({ ...attempt, readyEpochMs: 1800,
    loginMilestones: { ...attempt.loginMilestones, loginRequests: 2 } }, false)
  assert.equal(retried.outcome, 'unexpected_repeat')
  assert.equal(retried.loginDeadlineMet, false)
})

test('login time attribution is unverified when a receipt follows the already usable page', () => {
  const loginMilestones = { loginRequests: 1, documentRequests: 0, requestSentEpochMs: 1010,
    sessionReceivedEpochMs: 1200, catalogReceivedEpochMs: 2000, catalogVisibleEpochMs: 1340 }
  const attempt = { business: 'login', clickedEpochMs: 1000, readyEpochMs: 1400, loginMilestones, requests: [] }
  const result = comparisonAttempt(attempt, false)
  assert.equal(result.outcome, 'missing_capture')
  assert.equal(result.issue.reason, 'login_milestones_out_of_order')
  assert.equal(result.loginDeadlineMet, false)

  const missing = comparisonAttempt({ ...attempt, loginMilestones: { ...loginMilestones, catalogReceivedEpochMs: null } }, false)
  assert.equal(missing.issue.reason, 'login_milestones_missing')
  assert.equal(missing.loginDeadlineMet, false)
})

test('server stage export pairs interleaved requests and preserves repeated database acquisition', () => {
  const row = (requestId, event, ms, fields = {}) =>
    ({ requestId, event, kind: 'http', business: 'login', serverMonotonicNs: ms * 1e6, ...fields })
  const requests = serverRequestTimings([
    row('login', 'request_received', 100),
    row('login', 'pool_acquire_started', 101),
    row('directory', 'request_received', 102),
    row('directory', 'catalog_query_started', 103),
    row('login', 'pool_acquire_finished', 110),
    row('login', 'credential_verification_started', 112),
    row('directory', 'catalog_query_finished', 116),
    row('directory', 'response_sent', 121, { httpStatus: 200 }),
    row('login', 'credential_verification_finished', 130, { durationNs: 16e6 }),
    row('login', 'pool_acquire_started', 131),
    row('login', 'pool_acquire_finished', 132),
    row('login', 'response_sent', 140, { httpStatus: 200 }),
  ])

  assert.deepEqual(requests.get('directory'), { receivedMonotonicMs: 102, sentMonotonicMs: 121, httpStatus: 200,
    stages: [{ name: 'catalog_query', startedAfterReceiveMs: 1, durationMs: 13, outcome: 'finished' }] })
  assert.deepEqual(requests.get('login').stages, [
    { name: 'pool_acquire', startedAfterReceiveMs: 1, durationMs: 9, outcome: 'finished' },
    { name: 'credential_verification', startedAfterReceiveMs: 12, durationMs: 16, outcome: 'finished' },
    { name: 'pool_acquire', startedAfterReceiveMs: 31, durationMs: 1, outcome: 'finished' },
  ])
})

test('dispatch verification distinguishes a missed click from excess skew', () => {
  assert.deepEqual(clickTiming(123, [{ clickOffsetMs: 1 }, {}, { clickOffsetMs: 106 }]), {
    targetEpochMs: 123, spreadMs: 105, missing: 1, outsideWindow: 0, verified: false,
  })
})

test('later polling failure does not overwrite the first usable submission', () => {
  const identity = 'a1234567-1234-4234-9234-123456789abc'
  const post = '/api/change-results'
  const status = `${post}/${identity}`
  const required = [['POST', post], ['GET', status]]
  const requests = [
    { id: 'post', method: 'POST', path: post, status: 202, primary: true, expectedIdentity: identity,
      returnedIdentity: identity, sentEpochMs: 21, finishedEpochMs: 100 },
    { id: 'first', method: 'GET', path: status, status: 200, finishedEpochMs: 190,
      expectedIdentity: identity, returnedIdentity: identity },
    { id: 'later', method: 'GET', path: status, status: 503, finishedEpochMs: 300 },
  ]
  const result = comparisonAttempt({ business: 'small', businessRequestId: identity, required, requests,
    clickedEpochMs: 20, readyEpochMs: 210 }, true, new Map([['post', {}], ['first', {}], ['later', {}]]))
  assert.equal(result.outcome, 'usable')
  assert.equal(result.pageMs, 190)
  assert.deepEqual(result.requests.map(request => request.status), [202, 200, 503])
})

test('a simultaneous cohort cannot fire when an account lacks its action or acceptable clock', () => {
  const accounts = ['u001', 'u002', 'u003', 'u004']
  const sessions = [{ target: {} }, { target: {} }, { target: null }]
  const clocks = { u001: { before: { best: { uncertaintyMs: 0.8 } } }, u002: { before: { best: { uncertaintyMs: 26 } } },
    u003: { before: { best: { uncertaintyMs: 0.7 } } } }
  assert.deepEqual(unpreparedAccounts(accounts, sessions, clocks), ['u002', 'u003', 'u004'])
})
