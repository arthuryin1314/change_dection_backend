import assert from 'node:assert/strict'
import { test } from 'node:test'

import { summarizeAdmission } from './task_admission_report.mjs'

const targetEpochMs = 10000
const resources = { complete: true, saturated: false }
const row = (index, kind) => ({
  actor: `u00${index}`, kind, clickEpochMs: 10000 + index,
  posts: [{ httpStatus: 202, requestId: `${index}`, taskId: index, status: 'QUEUED', valid: true,
    completedEpochMs: 10300 }],
  display: { at: 10450, text: '排队中', taskId: index },
  lookup: { httpStatus: 200, taskId: index, valid: true, completedEpochMs: 10500 },
  foreignLookup: 404,
})

test('a task counts only when its first receipt, displayed status and independent owner lookup all match', () => {
  const rows = [row(1, 'identification'), row(2, 'classification'), row(3, 'binary')]
  assert.equal(summarizeAdmission({ rows, targetEpochMs, resources }).withinOneSecond, 3)

  rows[1].lookup.taskId = 3
  rows[2].display.taskId = 2
  assert.equal(summarizeAdmission({ rows, targetEpochMs, resources }).withinOneSecond, 1)
})

test('a late query, repeat submission and saturated driver cannot establish acceptance', () => {
  const rows = [row(1, 'identification'), row(2, 'classification'), row(3, 'binary')]
  rows[0].lookup.completedEpochMs = 11002
  rows[1].posts.push(rows[1].posts[0])
  const summary = summarizeAdmission({ rows, targetEpochMs, resources: { complete: true, saturated: true } })
  assert.equal(summary.firstAdmission, 2)
  assert.equal(summary.withinOneSecond, 1)
  assert.equal(summary.driverValid, false)
})
