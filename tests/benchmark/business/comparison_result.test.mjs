import assert from 'node:assert/strict'
import test from 'node:test'
import { comparisonAttempt, clickTiming, unpreparedAccounts } from './comparison_result.mjs'

test('a closed-detail sample retains the trusted click and its page endpoint', () => {
  const sample = comparisonAttempt({ clickedEpochMs: 1000, readyEpochMs: 1342, requests: [] }, false)
  assert.deepEqual([sample.outcome, sample.pageMs, sample.apiMs, sample.serverApiMs], ['usable', 342, null, null])
})

test('late readiness is preserved without changing the first timeout', () => {
  const sample = comparisonAttempt({ clickedEpochMs: 1000, readyEpochMs: 2200, timedOut: true, requests: [] }, false)
  assert.deepEqual([sample.outcome, sample.readyEpochMs, sample.pageMs], ['timeout', 2200, null])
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
