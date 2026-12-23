import assert from 'node:assert/strict'
import test from 'node:test'
import { describeFingerprintCpu, watchUploadProgress } from './attribution.mjs'

test('records an unavailable upload progress probe without rejecting the upload setup', async () => {
  const failures = []
  const confirm = { async evaluate() { throw new Error('A2_UPLOAD_PROGRESS_UNAVAILABLE') } }
  const stop = await watchUploadProgress(confirm, failures)

  assert.equal(stop, null)
  assert.deepEqual(failures, [{ stage: 'upload_progress_install', failure: 'Error' }])
})

test('attributes only complete intervals inside the verified file fingerprint phase', () => {
  const observed = describeFingerprintCpu({
    mode: 'business', startEpochMs: 100, initializedEpochMs: 700, expectedMd5: 'ab', submittedMd5: 'ab',
    roles: { driver: 12, preview: 13, server: 14 },
    snapshots: [
      { stage: 'before_click', processes: [{ id: 20, type: 'renderer', cpuTime: 1 }],
        scriptDurationSeconds: 1, taskDurationSeconds: 2, nodeCpuMicros: 1000 },
      { stage: 'upload_initialize', processes: [{ id: 20, type: 'renderer', cpuTime: 1.4 }],
        scriptDurationSeconds: 1.35, taskDurationSeconds: 2.5, nodeCpuMicros: 3000 },
    ],
    samples: [
      { sampleMs: 110, intervalMs: 200, hotProcesses: { 12: 99 } },
      { sampleMs: 310, intervalMs: 200, hotProcesses: { 20: 99, 12: 100, 70: 95 } },
      { sampleMs: 510, intervalMs: 200, hotProcesses: { 20: 102 } },
      { sampleMs: 710, intervalMs: 200, hotProcesses: { 13: 99 } },
    ],
  })

  assert.equal(observed.durationMs, 600)
  assert.equal(observed.fingerprintStage, 'measured')
  assert.equal(observed.md5Matches, true)
  assert.equal(observed.pageScriptDurationMs, 350)
  assert.equal(observed.pageTaskDurationMs, 500)
  assert.equal(observed.nodeDriverCpuMs, 2)
  assert.deepEqual(observed.processCpu, [{ pid: 20, role: 'chrome_renderer', cpuMs: 400 }])
  assert.deepEqual(observed.insideStage.map(({ pid, role, sampledHotMs }) => [pid, role, sampledHotMs]),
    [[12, 'node_driver', 200], [20, 'chrome_renderer', 400], [70, 'unknown', 200]])
})

test('keeps missing browser metrics and activity outside the fingerprint stage separate', () => {
  const observed = describeFingerprintCpu({ mode: 'business', startEpochMs: null, initializedEpochMs: 700,
    expectedMd5: 'expected', submittedMd5: 'different', roles: { driver: 12, preview: 13, server: 14 },
    snapshots: [{ stage: 'upload_initialize', processes: [], scriptDurationSeconds: 1.35 }],
    samples: [{ sampleMs: 310, intervalMs: 200, hotProcesses: { 12: 100 } },
      { sampleMs: 500, intervalMs: 190, hotProcesses: {} }],
  })
  assert.equal(observed.durationMs, null)
  assert.equal(observed.md5Matches, false)
  assert.equal(observed.pageScriptDurationMs, null)
  assert.equal(observed.fingerprintStage, 'missing')
  assert.equal(observed.insideStage, null)
  assert.equal(observed.insideStageFlags, null)
  assert.equal(observed.afterStageFlags, null)
  assert.equal(observed.processCpu, null)
  assert.deepEqual(observed.fullRun.map(({ role }) => role), ['node_driver'])
})

test('direct transfer has no fingerprint stage and does not infer cold CPU from missing samples', () => {
  const direct = { mode: 'direct', roles: { driver: 12, preview: 13, server: 14 }, snapshots: [] }
  const sample = { sampleMs: 310, intervalMs: 200, hotProcesses: {} }
  const missing = describeFingerprintCpu({ ...direct, samples: [sample] })
  assert.equal(missing.fingerprintStage, 'not_applicable')
  assert.equal(missing.md5Matches, null)
  assert.equal(missing.insideStage, null)
  assert.equal(missing.fullRun, null)
  assert.equal(missing.processCpu, null)

  const complete = describeFingerprintCpu({ ...direct, samples: [sample, { ...sample, sampleMs: 510 }] })
  assert.deepEqual(complete.fullRun, [])
})
