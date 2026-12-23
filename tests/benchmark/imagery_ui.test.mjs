import assert from 'node:assert/strict'
import test from 'node:test'
import { expectedHistoryId, historyDetailUrl } from './imagery_ui.mjs'

test('history links identify the frozen owner result even when displayed names collide', () => {
  const fixture = { historyResultId: 17, binaryTaskId: '00000000000000000000000000000003', historyTitle: 'Shared title' }
  const newer = { ...fixture, historyResultId: 26 }
  assert.equal(expectedHistoryId(fixture, 'classification'), '17')
  assert.notEqual(historyDetailUrl('http://127.0.0.1:5259', fixture, 'classification'),
    historyDetailUrl('http://127.0.0.1:5259', newer, 'classification'))
  const link = new URL(historyDetailUrl('http://127.0.0.1:5259', fixture, 'binary'))
  assert.equal(link.pathname, '/changeDetection/change-history')
  assert.equal(link.searchParams.get('mode'), 'binary')
  assert.equal(link.searchParams.get('resultId'), `binary:${fixture.binaryTaskId}`)
})
