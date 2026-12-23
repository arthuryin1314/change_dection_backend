import assert from 'node:assert/strict'
import { test } from 'node:test'

import { summarizeResources } from '../measurement_resources.mjs'
import { summarizeRound } from './result.mjs'

function pairedRound() {
  const browserClock = { offsetMs: 10, uncertaintyMs: 1 }
  const serverClock = { offsetMs: -5, uncertaintyMs: 1 }
  const common = { clock: browserClock, responseStatus: 200, isolated: true }
  const browsers = [
    { ...common, session: 'b001', responseSession: 'b001', dispatchMs: 1013,
      clickMs: 1014, requestMs: 1020, responseEndMs: 1534, usableMs: 1550 },
    { ...common, session: 'b002', responseSession: 'b002', dispatchMs: 1020,
      clickMs: 1021, requestMs: 1024, responseEndMs: 1540, usableMs: 1552 },
  ]
  const serverRows = [
    { session: 'b001', receiveMs: 1007, replyMs: 1509, waitMs: 502 },
    { session: 'b002', receiveMs: 1012, replyMs: 1515, waitMs: 503 },
  ]
  const resources = { saturated: false, complete: true }
  return {
    sessions: ['b001', 'b002'], targetMs: 1000, browsers, serverRows,
    serverClockBefore: serverClock, serverClockAfter: serverClock,
    preparationResources: { complete: false, saturated: false },
    driverResources: resources, serverResources: resources,
  }
}

test('calibration measures peak overlap and keeps an unmatched browser identity visible', () => {
  const round = pairedRound()
  const measured = summarizeRound(round)
  assert.equal(measured.status, 'verified')
  assert.equal(measured.browserPeak, 2)
  assert.equal(measured.serverPeak, 2)
  assert.equal(measured.clickSpreadMs, 7)
  assert.deepEqual(measured.rows.map(row => row.overheadMs), [34, 28])

  round.browsers[0].responseSession = 'b002'
  const unmatched = summarizeRound(round)
  assert.equal(unmatched.status, 'unverified')
  assert.equal(unmatched.rows[0].complete, false)
  assert.equal(unmatched.rows[0].browser.responseSession, 'b002')
})

test('staggered requests remain unverified even when both browsers finish successfully', () => {
  const round = pairedRound()
  Object.assign(round.browsers[1], {
    dispatchMs: 1530, clickMs: 1531, requestMs: 1534, responseEndMs: 2050, usableMs: 2062,
  })
  Object.assign(round.serverRows[1], { receiveMs: 1509, replyMs: 2012 })
  const result = summarizeRound(round)
  assert.deepEqual(result.rows.map(row => row.complete), [true, true])
  assert.equal(result.browserPeak, 1)
  assert.equal(result.serverPeak, 1)
  assert.equal(result.status, 'unverified')
  assert.ok(result.failures.includes('peak_overlap_shortfall'))
})

test('a missing browser sample retains its independently captured server record', () => {
  const round = pairedRound()
  round.browsers.shift()
  const result = summarizeRound(round)
  assert.equal(result.status, 'unverified')
  assert.ok(result.failures.includes('incomplete_or_mismatched_samples'))
  assert.equal(result.rows[0].browser, null)
  assert.equal(result.rows[0].server.session, 'b001')
})

test('driver CPU saturation makes an otherwise synchronized and complete round unverified', () => {
  const round = pairedRound()
  const samples = Array.from({ length: 5 }, (_, index) => ({
    sampleMs: 1000 + index * 200, intervalMs: 200,
    hostCpuPercent: 30, hostAvailableBytes: 8 * 1024 ** 3, hostTotalBytes: 16 * 1024 ** 3,
    hotProcesses: { 37: 98 },
  }))
  assert.equal(summarizeResources(samples.slice(0, 4)).saturated, false)
  round.driverResources = summarizeResources(samples)
  assert.deepEqual(round.driverResources.flags, ['process_cpu'])
  const result = summarizeRound(round)
  assert.equal(result.status, 'unverified')
  assert.deepEqual(result.failures, ['driver_saturated'])
})

test('driver saturation during preparation makes a valid firing window unverified', () => {
  const round = pairedRound()
  round.preparationResources = { complete: true, saturated: true, flags: ['process_cpu'] }
  const result = summarizeRound(round)
  assert.equal(result.browserPeak, 2)
  assert.equal(result.serverPeak, 2)
  assert.equal(result.status, 'unverified')
  assert.deepEqual(result.failures, ['driver_preparation_saturated'])
})

test('fixed-delay control returns the requesting session and records its isolated round', async () => {
  const { createControlServer } = await import('./server.mjs')
  const server = createControlServer()
  await new Promise((resolve, reject) => server.listen(0, '127.0.0.1', resolve).once('error', reject))
  try {
    const base = `http://127.0.0.1:${server.address().port}`
    const unprepared = await fetch(`${base}/wait/run-one/b001`)
    assert.equal(unprepared.status, 404)
    const page = await fetch(`${base}/page/run-one/b001`)
    assert.equal(page.headers.get('cache-control'), 'no-store')
    await page.text()
    const response = await fetch(`${base}/wait/run-one/b001`)
    const sample = await response.json()
    assert.equal(response.status, 200)
    assert.equal(sample.session, 'b001')
    assert.equal(sample.run, 'run-one')
    assert.ok(sample.waitMs >= 498)
    const round = await fetch(`${base}/round/run-one`).then(result => result.json())
    assert.deepEqual(round.rows, [sample])
    const otherRound = await fetch(`${base}/round/run-other`).then(result => result.json())
    assert.deepEqual(otherRound.rows, [])
  } finally {
    await new Promise((resolve, reject) => server.close(error => error ? reject(error) : resolve()))
  }
})
