import assert from 'node:assert/strict'
import test from 'node:test'
import { describeFingerprintCpu } from './attribution.mjs'

test('attributes only complete intervals inside the verified file fingerprint phase', () => {
  const observed = describeFingerprintCpu({
    startEpochMs: 100, initializedEpochMs: 700, expectedMd5: 'ab', submittedMd5: 'ab',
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
  assert.equal(observed.md5Matches, true)
  assert.equal(observed.pageScriptDurationMs, 350)
  assert.equal(observed.pageTaskDurationMs, 500)
  assert.equal(observed.nodeDriverCpuMs, 2)
  assert.deepEqual(observed.processCpu, [{ pid: 20, role: 'chrome_renderer', cpuMs: 400 }])
  assert.deepEqual(observed.insideStage.map(({ pid, role, sampledHotMs }) => [pid, role, sampledHotMs]),
    [[12, 'node_driver', 200], [20, 'chrome_renderer', 400], [70, 'unknown', 200]])
})

test('keeps missing browser metrics and activity outside the fingerprint stage separate', () => {
  const observed = describeFingerprintCpu({ startEpochMs: null, initializedEpochMs: 700,
    expectedMd5: 'expected', submittedMd5: 'different', roles: { driver: 12, preview: 13, server: 14 },
    snapshots: [{ stage: 'upload_initialize', processes: [], scriptDurationSeconds: 1.35 }],
    samples: [{ sampleMs: 310, intervalMs: 200, hotProcesses: { 12: 100 } }],
  })
  assert.equal(observed.durationMs, null)
  assert.equal(observed.md5Matches, false)
  assert.equal(observed.pageScriptDurationMs, null)
  assert.deepEqual(observed.insideStage, [])
  assert.deepEqual(observed.fullRun.map(({ role }) => role), ['node_driver'])
})
