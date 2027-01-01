import assert from 'node:assert/strict'
import { test } from 'node:test'

import { summarizeAdmission } from './task_admission_report.mjs'

const targetEpochMs = 10000
const resources = { complete: true, saturated: false }
const row = (index, kind) => ({
  actor: `u00${index}`, kind, clickEpochMs: 10000 + index, armedBeforeTarget: true,
  posts: [{ httpStatus: 202, requestId: `${index}`, taskId: index, status: 'QUEUED', valid: true,
    completedEpochMs: 10300 }],
  display: { at: 10450, text: '排队中', taskId: index, linkId: index },
  lookup: { httpStatus: 200, taskId: index, valid: true, completedEpochMs: 10500 },
  foreignLookup: 404,
})
const report = (rows, overrides) => summarizeAdmission({
  rows, targetEpochMs, resources, preparationResources: resources, ...overrides,
})

test('a task counts only when its first receipt, displayed status and independent owner lookup all match', () => {
  const rows = [row(1, 'identification'), row(2, 'classification'), row(3, 'binary')]
  assert.equal(report(rows).withinOneSecond, 3)
  assert.equal(report(rows).browserPassed, true)

  rows[1].lookup.taskId = 3
  rows[2].display.taskId = 2
  assert.equal(report(rows).withinOneSecond, 1)
  assert.equal(report(rows).browserPassed, false)
})

test('visible progress without a link to the admitted task cannot establish acceptance', () => {
  const rows = [row(1, 'identification'), row(2, 'classification'), row(3, 'binary')]
  rows[1].display.linkId = null
  rows[2].display.linkId = 2
  const summary = report(rows)
  assert.equal(summary.withinOneSecond, 1)
  assert.deepEqual(summary.outcomes.slice(1).map(outcome => outcome.failures), [
    ['missing_visible_status'], ['missing_visible_status'],
  ])
  assert.equal(summary.browserPassed, false)
})

test('a late query or repeat submission cannot establish acceptance', () => {
  const rows = [row(1, 'identification'), row(2, 'classification'), row(3, 'binary')]
  rows[0].lookup.completedEpochMs = 11002
  rows[1].posts.push(rows[1].posts[0])
  const summary = report(rows)
  assert.equal(summary.firstAdmission, 2)
  assert.equal(summary.withinOneSecond, 1)
  assert.equal(summary.browserPassed, false)
})

test('timely receipts alone cannot pass an unsynchronized or saturated measurement', () => {
  const rows = [row(1, 'identification'), row(2, 'classification')]
  for (const overrides of [{ resources: { complete: true, saturated: true } },
    { preparationResources: { complete: false, saturated: false } }, { targetEpochMs: 9500 }]) {
    const summary = report(rows, overrides)
    assert.equal(summary.withinOneSecond, 2)
    assert.equal(summary.driverValid, false)
    assert.equal(summary.browserPassed, false)
  }
})

test('timely task observations cannot pass duplicate tasks or incomplete cross-user checks', () => {
  const first = row(1, 'identification')
  const second = row(2, 'classification')
  const duplicate = report([first, { ...first, actor: second.actor }])
  assert.equal(duplicate.withinOneSecond, 2)
  assert.equal(duplicate.duplicateTasks, true)
  assert.equal(duplicate.browserPassed, false)

  for (const status of [undefined, 200]) {
    second.foreignLookup = status
    const summary = report([first, second])
    assert.equal(summary.withinOneSecond, 2)
    assert.equal(summary.ownerIsolation, 1)
    assert.deepEqual(summary.outcomes[1].failures, ['missing_foreign_denial'])
    assert.equal(summary.browserPassed, false)
  }
})
