import assert from 'node:assert/strict'
import test from 'node:test'
import { comparisonAttempt, clickTiming } from './comparison_result.mjs'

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
