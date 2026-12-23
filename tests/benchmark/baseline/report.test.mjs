import assert from 'node:assert/strict'
import { spawnSync } from 'node:child_process'
import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import { analyzeTiming } from './report.mjs'

function run(round, timing, timingOrder, waits) {
  return {
    scenario: 'login', concurrency: 2, round, timing, timingOrder,
    runId: `test-${round}-${timing}`, comparisonKey: 'fixed-copy-and-configuration',
    errors: [], verificationFailures: [], clickTiming: { targetEpochMs: 1_767_000_000_000 },
    attempts: waits.map((pageMs, index) => ({
      account: `u00${index + 1}`, inputKey: `owner-catalog-${index + 1}`,
      outcome: 'usable', clickOffsetMs: 10 + index, pageMs,
    })),
  }
}

const rounds = [1, 2].map(round => ({ scenario: 'login', concurrency: 2, round }))

test('compares matching employees separately for both execution orders', () => {
  const reports = [
    run(1, 'off', 1, [100, 300]), run(1, 'on', 2, [120, 330]),
    run(2, 'on', 1, [140, 350]), run(2, 'off', 2, [110, 310]),
  ]
  const result = analyzeTiming({ rounds }, reports.reverse())
  const [group] = result.groups
  assert.equal(group.status, 'verified')
  const [first, second] = group.rounds
  assert.deepEqual(first.off.page, { medianMs: 200, p95Ms: 300, maxMs: 300 })
  assert.deepEqual(first.on.page, { medianMs: 225, p95Ms: 330, maxMs: 330 })
  assert.deepEqual(first.differences.page.medianMs, { deltaMs: 25, percent: 12.5 })
  assert.deepEqual(first.pairs.map(({ account, deltaMs }) => [account, deltaMs]), [['u001', 20], ['u002', 30]])
  assert.deepEqual(second.order, ['on', 'off'])
  assert.deepEqual(group.pageVariation.medianMs, { offRangeMs: 10, onRangeMs: 20, deltaRangeMs: 10 })
})

test('retains timeout, failure and missing data even when the pair is unusable', () => {
  const off = run(1, 'off', 1, [100, 300])
  off.attempts[1].outcome = 'timeout'
  off.verificationFailures.push({ reason: 'resource_saturation', role: 'driver' })
  const on = run(1, 'on', 2, [120, 330])
  on.attempts[0].outcome = 'request_failed'
  on.attempts.pop()
  const result = analyzeTiming({ rounds }, [off, on])
  const [group] = result.groups
  assert.equal(result.status, 'unverified')
  const [first, second] = group.rounds
  assert.equal(first.status, 'unverified')
  assert.equal(first.differences, null)
  assert.deepEqual(first.off.counts, { expected: 2, sampled: 2, firstSuccess: 1, failed: 0, timeout: 1, missing: 0 })
  assert.deepEqual(first.on.counts, { expected: 2, sampled: 1, firstSuccess: 0, failed: 1, timeout: 0, missing: 1 })
  assert.ok(first.off.failures.some(failure => failure.reason === 'resource_saturation' && failure.role === 'driver'))
  assert.equal(second.off.counts.missing, 2)
  assert.equal(second.on.counts.missing, 2)
  assert.equal(group.pageVariation.medianMs.deltaRangeMs, null)
})

test('requires matching inputs, synchronized clicks, and alternating orders', () => {
  const reports = [
    run(1, 'off', 1, [100, 300]), run(1, 'on', 2, [120, 330]),
    run(2, 'off', 1, [110, 310]), run(2, 'on', 2, [140, 350]),
  ]
  reports[1].comparisonKey = 'different-cache-state'
  reports[1].attempts[0].inputKey = 'a-different-catalog'
  reports[1].attempts[1].clickOffsetMs = 121
  const [group] = analyzeTiming({ rounds }, reports).groups
  const [first] = group.rounds
  assert.equal(group.status, 'unverified')
  assert.equal(first.differences, null)
  assert.ok(group.failures.some(failure => failure.reason === 'non_alternating_timing_order'))
  assert.ok(first.on.failures.some(failure => failure.reason === 'unsynchronized_clicks'))
  assert.ok(first.failures.some(failure => failure.reason === 'different_conditions'))
  assert.ok(first.failures.some(failure => failure.reason === 'different_account_input' && failure.account === 'u001'))
})

test('the CLI writes an unverified report when an entire planned pair is missing', async () => {
  const directory = await mkdtemp(join(tmpdir(), 'a2-report-'))
  try {
    const plan = join(directory, 'plan.json')
    const output = join(directory, 'analysis.json')
    await writeFile(plan, JSON.stringify({ rounds }))
    const cli = fileURLToPath(new URL('./report.mjs', import.meta.url))
    const execution = spawnSync(process.execPath, [cli, '--plan', plan, '--output', output], { encoding: 'utf8' })
    assert.equal(execution.status, 1, execution.stderr)
    const analysis = JSON.parse(await readFile(output, 'utf8'))
    assert.equal(analysis.status, 'unverified')
    assert.equal(analysis.groups[0].rounds[0].off.counts.missing, 2)
    assert.equal(analysis.groups[0].rounds[0].on.failures[0].reason, 'missing_run')
  } finally {
    await rm(directory, { recursive: true })
  }
})

test('independent baseline collection labels measured overruns and missing runs separately', () => {
  const plan = {
    baselineTimingReason: 'Lightweight timing selected after the comparison',
    baselineRuns: [{ scenario: 'login', concurrency: 2, round: 1, timing: 'off' },
      { scenario: 'login', concurrency: 2, round: 2, timing: 'off' }],
  }
  const report = analyzeTiming(plan, [run(1, 'off', 1, [900, 1200])])
  const [measured, missing] = report.baseline
  assert.equal(measured.status, 'verified')
  assert.deepEqual(measured.target, { limitMs: 1000, status: 'outside_target', overLimit: 1 })
  assert.equal(measured.page.maxMs, 1200)
  assert.equal(missing.status, 'unverified')
  assert.equal(missing.target.status, 'unverified')
})
