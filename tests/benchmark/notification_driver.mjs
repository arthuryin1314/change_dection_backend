import { readFileSync } from 'node:fs'
import { setTimeout as pause } from 'node:timers/promises'

import { startResourceSampler, summarizeResources } from './measurement_resources.mjs'
import { calibrationCriteria } from './calibration/criteria.mjs'

const fixture = JSON.parse(readFileSync(0, 'utf8'))
const { origin, runId, samplePython, serverPid, accounts } = fixture
const probes = [
  ['unread', '/api/notifications/unread', 100],
  ['list20', '/api/notifications?limit=20', 20],
  ['list100', '/api/notifications?limit=100', 100],
]
const sampleCount = 20

async function login(account) {
  const response = await fetch(origin + '/api/users/login', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ telNum: account.phone, password: account.password }),
  })
  const { data } = await response.json()
  if (response.status !== 200 || data.userInfo.id !== account.id) {
    throw new Error('Isolated login did not match the fixture')
  }
  return `Bearer ${data.token}`
}

async function sample(authorization, phase, round) {
  const results = []
  for (const [name, path, expected] of probes) {
    const requestId = `${runId}/u002/${name}/${phase}/${round}`
    const started = performance.now()
    let status = null
    let count = null
    let failure = null
    try {
      const response = await fetch(origin + path, {
        headers: { authorization, 'x-baseline-request': requestId },
        signal: AbortSignal.timeout(10_000),
      })
      status = response.status
      const { data } = await response.json()
      if (status === 200) count = name === 'unread' ? data.unread_count : data.items.length
      if (status !== 200 || count !== expected) failure = 'wrong_status_or_count'
    } catch (error) {
      failure = error.name
    }
    results.push({ phase, name, requestId, status, count, failure, elapsedMs: performance.now() - started })
  }
  return results
}

async function generateReport(authorization) {
  const requestId = `${runId}/u001/classification-pdf/heavy/1`
  const started = performance.now()
  try {
    const response = await fetch(origin + `/api/change-results/history/${accounts[0].historyResultId}/report.pdf`, {
      headers: { authorization, 'x-baseline-request': requestId },
      signal: AbortSignal.timeout(120_000),
    })
    const bytes = Buffer.from(await response.arrayBuffer())
    return {
      requestId, status: response.status, contentType: response.headers.get('content-type'),
      magic: bytes.subarray(0, 4).toString(), bytes: bytes.length, elapsedMs: performance.now() - started,
    }
  } catch (error) {
    return { requestId, failure: error.name, elapsedMs: performance.now() - started }
  }
}

const [reporter, reader] = await Promise.all(accounts.map(login))
const driver = startResourceSampler(samplePython, process.pid)
const server = startResourceSampler(samplePython, serverPid, process.pid)
try {
  await Promise.all([driver.ready, server.ready])
  await sample(reader, 'warmup', 1)
  const samples = []
  for (let round = 1; round <= sampleCount; round++) {
    samples.push(...await sample(reader, 'normal', round))
    await pause(75)
  }
  const report = generateReport(reporter)
  await pause(600)
  for (let round = 1; round <= sampleCount; round++) {
    samples.push(...await sample(reader, 'heavy', round))
    await pause(75)
  }
  process.stdout.write(JSON.stringify({
    runId, sampleCount, samples, report: await report, node: process.version,
    resourceCriteria: calibrationCriteria,
    resources: { driver: summarizeResources(driver.samples), server: summarizeResources(server.samples) },
  }))
} finally {
  await Promise.all([driver.stop(), server.stop()])
}
