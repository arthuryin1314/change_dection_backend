import { readFile, writeFile } from 'node:fs/promises'
import { parseArgs } from 'node:util'
import { calibrationCriteria } from '../calibration/criteria.mjs'

const modes = ['off', 'on']
const measures = ['medianMs', 'p95Ms', 'maxMs']
const targetMs = Object.freeze({ login: 1000, small: 1000, whole: 1000, history: 2000 })
const present = value => typeof value === 'string' && value.trim().length > 0

function groupKey({ scenario, concurrency }) {
  return `${scenario}/${concurrency}`
}

function conditionKey(condition) {
  return `${groupKey(condition)}/${condition.round}/${condition.timing}`
}

function validCondition(row) {
  return row && Object.hasOwn(targetMs, row.scenario) && Number.isSafeInteger(row.concurrency) &&
    row.concurrency > 0 && Number.isSafeInteger(row.round) && row.round > 0
}

function distribution(values) {
  const sorted = values.toSorted((a, b) => a - b)
  const length = sorted.length
  if (length === 0) return { medianMs: null, p95Ms: null, maxMs: null }
  return {
    medianMs: (sorted[Math.floor((length - 1) / 2)] + sorted[Math.floor(length / 2)]) / 2,
    p95Ms: sorted[Math.ceil(length * 0.95) - 1],
    maxMs: sorted.at(-1),
  }
}

function usable(attempt) {
  return attempt.outcome === 'usable' && Number.isFinite(attempt.pageMs) && attempt.pageMs >= 0
}

function summarizeCondition(run, expected) {
  const counts = { expected, sampled: 0, firstSuccess: 0, failed: 0, timeout: 0, missing: expected }
  const failures = []
  const attempts = new Map()
  const successes = []
  let synchronization = null
  if (!run) failures.push({ reason: 'missing_run' })
  else {
    failures.push(...run.verificationFailures)
    if (run.errors.length > 0) failures.push({ reason: 'driver_error', errors: run.errors })
    for (const attempt of run.attempts) {
      const { account, outcome } = attempt
      if (attempts.has(account)) {
        failures.push({ reason: 'duplicate_account', account })
        continue
      }
      attempts.set(account, attempt)
      if (usable(attempt)) {
        counts.firstSuccess++
        successes.push(attempt)
      } else if (outcome === 'timeout') counts.timeout++
      else if (outcome !== 'missing_capture' && outcome !== 'usable') counts.failed++
    }
    counts.sampled = counts.firstSuccess + counts.failed + counts.timeout
    counts.missing = Math.max(0, expected - attempts.size) + attempts.size - counts.sampled
    if (counts.missing > 0) failures.push({ reason: 'missing_samples', count: counts.missing })
    if (attempts.size > expected) failures.push({ reason: 'unexpected_sample_count', count: attempts.size })
    const offsets = [...attempts.values()].map(attempt => attempt.clickOffsetMs).filter(Number.isFinite)
    const earliestMs = offsets.length ? Math.min(...offsets) : null
    const latestMs = offsets.length ? Math.max(...offsets) : null
    const spreadMs = offsets.length ? latestMs - earliestMs : null
    synchronization = { clicked: offsets.length, earliestMs, latestMs, spreadMs }
    if (!Number.isFinite(run.clickTiming?.targetEpochMs) || offsets.length !== expected ||
        earliestMs < calibrationCriteria.earliestClickMs || latestMs > calibrationCriteria.latestClickMs ||
        spreadMs > calibrationCriteria.maxClickSpreadMs) failures.push({ reason: 'unsynchronized_clicks' })
  }
  const page = distribution(successes.map(attempt => attempt.pageMs))
  const api = distribution(successes.map(attempt => attempt.apiMs).filter(Number.isFinite))
  const serverApi = distribution(successes.map(attempt => attempt.serverApiMs).filter(Number.isFinite))
  return { summary: { runId: run?.runId ?? null, counts, failures, synchronization, page, api, serverApi }, attempts }
}

function compareRound(planned, reports) {
  const [offRun, onRun] = modes.map(timing => reports.get(conditionKey({ ...planned, timing })))
  const { summary: off, attempts: offAttempts } = summarizeCondition(offRun, planned.concurrency)
  const { summary: on, attempts: onAttempts } = summarizeCondition(onRun, planned.concurrency)
  const order = [offRun, onRun].filter(Boolean).toSorted((a, b) => a.timingOrder - b.timingOrder)
    .map(run => run.timing)
  const failures = []
  const pairs = []
  for (const account of new Set([...offAttempts.keys(), ...onAttempts.keys()])) {
    const before = offAttempts.get(account)
    const after = onAttempts.get(account)
    if (!before || !after || !present(before.inputKey) || before.inputKey !== after.inputKey) {
      failures.push({ reason: 'different_account_input', account })
      continue
    }
    if (usable(before) && usable(after)) {
      pairs.push({ account, inputKey: before.inputKey, offMs: before.pageMs, onMs: after.pageMs })
    }
  }
  let comparisonKey = null
  if (offRun && onRun) {
    if (present(offRun.comparisonKey) && offRun.comparisonKey === onRun.comparisonKey) comparisonKey = offRun.comparisonKey
    else failures.push({ reason: 'different_conditions' })
    const sequence = [offRun.timingOrder, onRun.timingOrder]
    if (!sequence.includes(1) || !sequence.includes(2)) failures.push({ reason: 'unknown_timing_order' })
  }
  if (pairs.length !== planned.concurrency) failures.push({ reason: 'incomplete_success_pairs', count: pairs.length })
  const verified = failures.length === 0 && off.failures.length === 0 && on.failures.length === 0
  const differences = verified ? { page: Object.fromEntries(measures.map(key => {
    const deltaMs = on.page[key] - off.page[key]
    return [key, { deltaMs, percent: off.page[key] > 0 ? deltaMs / off.page[key] * 100 : null }]
  })) } : null
  return { round: planned.round, status: verified ? 'verified' : 'unverified', comparisonKey, order,
    off, on, failures, differences, pairs: pairs.map(pair => ({ ...pair,
      deltaMs: verified ? pair.onMs - pair.offMs : null,
      percent: verified && pair.offMs > 0 ? (pair.onMs - pair.offMs) / pair.offMs * 100 : null,
    })) }
}

const valueRange = values => values.length > 1 ? Math.max(...values) - Math.min(...values) : null

export function analyzeTiming(plan, reports) {
  const roundsPlan = plan?.rounds ?? []
  const baselinePlan = plan?.baselineRuns ?? []
  if (!Array.isArray(roundsPlan) || !roundsPlan.every(validCondition) || !Array.isArray(baselinePlan) ||
      !baselinePlan.every(row => validCondition(row) && modes.includes(row.timing)) ||
      roundsPlan.length + baselinePlan.length === 0) {
    throw new Error('The plan must list expected scenario, concurrency and round values')
  }
  const expected = [...roundsPlan.flatMap(row => modes.map(timing => conditionKey({ ...row, timing }))),
    ...baselinePlan.map(conditionKey)]
  if (new Set(expected).size !== expected.length) throw new Error('The plan repeats an expected condition')
  const expectedKeys = new Set(expected)
  const byCondition = new Map()
  const runIds = new Set()
  for (const report of reports) {
    if (!validCondition(report) || !modes.includes(report.timing) || !present(report.runId) ||
        !Array.isArray(report.errors) || !Array.isArray(report.verificationFailures) ||
        !Array.isArray(report.attempts) || !report.attempts.every(row => present(row?.account) && present(row.outcome))) {
      throw new Error('A run report is missing its condition, run ID, failures or per-account observations')
    }
    const key = conditionKey(report)
    if (!expectedKeys.has(key)) throw new Error(`Unplanned condition ${key}`)
    if (byCondition.has(key) || runIds.has(report.runId)) throw new Error(`Duplicate condition or run ID for ${key}`)
    byCondition.set(key, report)
    runIds.add(report.runId)
  }
  const groups = Object.values(Object.groupBy(roundsPlan, groupKey)).map(planned => {
    const [{ scenario, concurrency }] = planned
    const rounds = planned.toSorted((a, b) => a.round - b.round).map(row => compareRound(row, byCondition))
    const validRounds = rounds.filter(round => round.status === 'verified')
    const failures = []
    if (rounds.length < 2) failures.push({ reason: 'alternating_repeats_missing' })
    if (rounds.some((round, index) => index > 0 && round.order.length === 2 &&
        round.order[0] === rounds[index - 1].order[0])) failures.push({ reason: 'non_alternating_timing_order' })
    const repeatInputs = validRounds.map(round => JSON.stringify([round.comparisonKey,
      round.pairs.map(({ account, inputKey }) => [account, inputKey]).toSorted()]))
    if (new Set(repeatInputs).size > 1) failures.push({ reason: 'different_conditions_between_rounds' })
    const pageVariation = Object.fromEntries(measures.map(key => [key, {
      offRangeMs: valueRange(validRounds.map(round => round.off.page[key])),
      onRangeMs: valueRange(validRounds.map(round => round.on.page[key])),
      deltaRangeMs: valueRange(validRounds.map(round => round.differences.page[key].deltaMs)),
    }]))
    const verified = validRounds.length === rounds.length && failures.length === 0
    const impact = Object.fromEntries(measures.map(key => {
      if (!verified) return [key, 'unverified']
      const deltas = validRounds.map(round => round.differences.page[key].deltaMs)
      const variation = Math.max(pageVariation[key].offRangeMs, pageVariation[key].onRangeMs)
      if (deltas.every(delta => delta > variation)) return [key, 'increase_exceeds_round_variation']
      if (deltas.every(delta => delta < -variation)) return [key, 'decrease_exceeds_round_variation']
      return [key, 'effect_not_resolved_by_repeats']
    }))
    return { scenario, concurrency, status: verified ? 'verified' : 'unverified', failures, rounds, pageVariation, impact }
  })
  const baseline = baselinePlan.map(row => {
    const run = byCondition.get(conditionKey(row))
    const { summary, attempts } = summarizeCondition(run, row.concurrency)
    const limitMs = targetMs[row.scenario]
    const overLimit = [...attempts.values()].filter(attempt => usable(attempt) && attempt.pageMs > limitMs).length
    const verified = summary.failures.length === 0
    let status = 'unverified'
    if (verified) status = overLimit > 0 || summary.counts.firstSuccess < row.concurrency ? 'outside_target' : 'within_target'
    return { ...row, ...summary, status: verified ? 'verified' : 'unverified', target: { limitMs, status, overLimit } }
  })
  return { status: [...groups, ...baseline].every(item => item.status === 'verified') ? 'verified' : 'unverified', groups, baseline }
}

if (import.meta.main) {
  const { values, positionals } = parseArgs({
    options: { plan: { type: 'string' }, output: { type: 'string' } }, allowPositionals: true,
  })
  if (!values.plan || !values.output) throw new Error('Provide --plan, --output and any collected run JSON files')
  const plan = JSON.parse(await readFile(values.plan, 'utf8'))
  const reports = await Promise.all(positionals.map(async file => JSON.parse(await readFile(file, 'utf8'))))
  const analysis = analyzeTiming(plan, reports)
  const sources = reports.map(({ runId, scenario, concurrency, round, timing }, index) =>
    ({ runId, scenario, concurrency, round, timing, file: positionals[index] }))
  await writeFile(values.output, `${JSON.stringify({ plan, sources, ...analysis }, null, 2)}\n`, { flag: 'wx' })
  if (analysis.status === 'unverified') process.exitCode = 1
}
