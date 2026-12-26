import assert from 'node:assert/strict'
import { link, open, readFile, unlink } from 'node:fs/promises'
import { Agent } from 'node:http'
import { createRequire } from 'node:module'
import { dirname, resolve } from 'node:path'
import { setTimeout as delay } from 'node:timers/promises'
import { pathToFileURL } from 'node:url'
import { parseArgs } from 'node:util'

import { estimateClock, loadPlaywright, openSession } from '../browser.mjs'
import { armClick } from '../calibration/click.mjs'
import { calibrationCriteria } from '../calibration/criteria.mjs'
import { memoryReserveBytes, startResourceSampler, summarizeResources } from '../measurement_resources.mjs'
import { browserIssue, now, prepareBusiness } from './comparison_pages.mjs'
import { comparisonAttempt, clickTiming, serverRequestTimings, unpreparedAccounts } from './comparison_result.mjs'
import { observeLoginResources } from './login_resources.mjs'
import { observeClassificationDraws } from './page_timing.mjs'
import { limit } from './pages.mjs'
import { businessRunFailures } from './report.mjs'
import { observeRequests } from './requests.mjs'

const { values: options } = parseArgs({ options: {
  fixture: { type: 'string' }, output: { type: 'string' }, 'comparison-key': { type: 'string' },
  round: { type: 'string' }, 'timing-order': { type: 'string' }, port: { type: 'string', default: '5259' },
  dispatch: { type: 'string', default: 'trusted' },
  'driver-profile': { type: 'string', default: 'legacy' },
  'browser-instances': { type: 'string', default: '1' },
  frontend: { type: 'string', default: resolve(import.meta.dirname, '../../../../change_detection') },
  python: { type: 'string', default: 'python' }, 'timeout-ms': { type: 'string', default: '90000' },
} })
assert.ok(options.fixture && options.output && options['comparison-key'])
const round = Number(options.round)
const timingOrder = Number(options['timing-order'])
const timeout = Number(options['timeout-ms'])
const port = Number(options.port)
assert.ok(Number.isSafeInteger(round) && round >= 1 && [1, 2].includes(timingOrder))
assert.ok(Number.isSafeInteger(timeout) && timeout >= 1000)
assert.ok(Number.isSafeInteger(port) && port > 1023 && port <= 65_535)
assert.ok(['trusted', 'scheduled'].includes(options.dispatch))
assert.ok(['legacy', 'paced'].includes(options['driver-profile']))
const scheduled = options.dispatch === 'scheduled'
const paced = options['driver-profile'] === 'paced'
const browserCount = Number(options['browser-instances'])
assert.ok(Number.isSafeInteger(browserCount) && browserCount >= 1 && (paced ? browserCount <= 4 : browserCount === 1))
const dir = dirname(resolve(options.fixture))
const fixture = JSON.parse(await readFile(options.fixture, 'utf8'))
const { apiOrigin, runId, accounts, detailedTiming, scenario } = fixture
assert.match(runId, /^[a-f0-9]{32}$/)
assert.match(apiOrigin, /^http:\/\/127\.0\.0\.1:[1-9]\d{0,4}$/)
assert.ok(typeof detailedTiming === 'boolean' && ['login', 'small', 'whole', 'history'].includes(scenario))
assert.ok(accounts.length >= 1 && accounts.length <= 158)
assert.ok(browserCount <= accounts.length)
assert.equal(new Set(accounts.map(account => account.id)).size, accounts.length)
for (const [index, account] of accounts.entries()) {
  assert.equal(account.alias, `u${String(index + 1).padStart(3, '0')}`)
  assert.ok(/^\d{11}$/.test(account.phone) && typeof account.password === 'string' && Number.isSafeInteger(account.id))
}
const isolation = await fetch(`${apiOrigin}/api/__a1/clock`, { redirect: 'error', signal: AbortSignal.timeout(5000) })
const identity = await isolation.json()
assert.ok(isolation.ok && identity.runId === runId && identity.detailedTiming === detailedTiming)
const state = JSON.parse(await readFile(resolve(dir, 'state.json'), 'utf8'))
assert.ok(state.runId === runId && Number.isSafeInteger(state.pid) && state.pid > 0)
await (await open(resolve(dir, 'comparison-started'), 'wx')).close()
const pending = `${options.output}.writing`
const output = await open(pending, 'wx')

const origin = `http://127.0.0.1:${port}`
const attempts = accounts.map(account => ({ runId, account: account.alias, business: scenario, round,
  inputKey: [account.alias, scenario, account.beforeImageName, account.afterImageName].join('/'),
  clickedEpochMs: null, readyEpochMs: null, clickOffsetMs: null, requests: [] }))
const report = { runId, round, timing: detailedTiming ? 'on' : 'off', timingOrder, scenario,
  concurrency: accounts.length, comparisonKey: options['comparison-key'], capturedUtc: new Date().toISOString(), dispatch: options.dispatch,
  driverProfile: options['driver-profile'],
  browserInstances: browserCount, driverPid: process.pid,
  timingEvidence: { browserDetailedRequests: detailedTiming, serviceDetailedTiming: identity.detailedTiming,
    workerActive: fixture.workerActive, inferenceBoundary: fixture.inferenceBoundary },
  clocks: {}, resources: {}, preparationResources: {}, errors: [], verificationFailures: [] }
const sessions = []
const samplers = {}
const browsers = []
let frontendServer
let proxyAgent
let targetEpochMs = null
let localTarget = null
let stoppedMs = null
let memoryStop = null
let preparingAccount = accounts[0].alias
let watchingMemory = true
const preparingMs = now()

async function browserClock(page) {
  const samples = await page.evaluate(async expected => {
    const now = () => performance.timeOrigin + performance.now()
    const rows = []
    for (let i = 0; i < 5; i++) {
      const browserSentEpochMs = now()
      const response = await fetch('/api/__a1/clock', { cache: 'no-store', redirect: 'error', signal: AbortSignal.timeout(5000) })
      const browserReceivedEpochMs = now()
      const data = await response.json()
      if (!response.ok || data.runId !== expected.runId || data.detailedTiming !== expected.detailedTiming) {
        throw new Error('IsolatedRunNotConfirmed')
      }
      rows.push({ browserSentEpochMs, browserReceivedEpochMs, ...data })
    }
    return rows
  }, { runId, detailedTiming })
  return estimateClock(samples)
}

async function prepare(index) {
  const account = accounts[index]
  const sample = attempts[index]
  const session = await openSession(browsers[index % browserCount])
  sessions[index] = session
  const { page, context } = session
  page.setDefaultTimeout(30_000)
  // Block only the map dependency observed by #58, identically in both arms.
  await context.route('https://t0.tianditu.gov.cn/**', route => route.abort())
  if (scenario === 'history') await context.addInitScript(observeClassificationDraws)
  if (scenario === 'login' && detailedTiming) session.loginResources = await observeLoginResources(page, origin)
  if (detailedTiming && !paced) session.requests = await observeRequests(page, origin)
  const otherAccount = accounts.length > 1 ? accounts[index === 0 ? 1 : 0] : undefined
  session.business = await prepareBusiness({ page, origin, account, otherAccount, scenario, paced }, sample)
  const { locator } = session.business
  await locator.click({ trial: true })
  if (paced) {
    const cdp = await context.newCDPSession(page)
    try {
      const before = await cdp.send('Runtime.getHeapUsage')
      await cdp.send('HeapProfiler.collectGarbage')
      const after = await cdp.send('Runtime.getHeapUsage')
      sample.preparationHeap = { beforeBytes: before.usedSize, afterBytes: after.usedSize }
    } finally {
      await cdp.detach()
    }
  }
  report.clocks[account.alias] = { before: await browserClock(page) }
  await locator.evaluate((element, allowScheduled) => {
    if (allowScheduled) element.setAttribute('data-a2-action', '')
    window.a2Click = null
    element.addEventListener('click', event => {
      if (event.isTrusted || (allowScheduled && window.a1Click?.dispatchMs !== undefined)) {
        window.a2Click = performance.timeOrigin + event.timeStamp
      }
    }, { capture: true, once: true })
  }, scheduled)
  if (detailedTiming && paced) session.requests = await observeRequests(page, origin)
  const target = await locator.boundingBox()
  assert.ok(target)
  session.target = target
}

async function measure(session, index) {
  const sample = attempts[index]
  if (session?.target === undefined) return
  const { page, business, requests, target } = session
  const clock = report.clocks[sample.account]?.before.best
  page.setDefaultTimeout(timeout + 4000)
  requests?.start(sample, business.settings)
  const endpoint = business.endpoint(timeout + 4000).then(evidence => Object.assign(sample, evidence), error => {
    if (!sample.timedOut) sample.issue = browserIssue(error, 'endpoint')
  })
  try {
    if (scheduled) {
      if (memoryStop !== null) return
      if (clock === null || clock === undefined) throw new Error('BrowserClockMissing')
      await page.evaluate(armClick, { selector: '[data-a2-action]', targetMs: targetEpochMs - clock.offsetMs,
        requireHitTarget: true })
      await delay(Math.max(0, localTarget + 250 - now()))
      const evidence = await page.evaluate(() => ({ clicked: window.a2Click, dispatch: window.a1Click }))
      sample.clickedEpochMs = evidence.clicked
      sample.scheduledDispatch = evidence.dispatch
    } else {
      await delay(Math.max(0, localTarget - now()))
      if (memoryStop !== null) return
      await page.mouse.click(target.x + target.width / 2, target.y + target.height / 2)
      sample.clickedEpochMs = await page.evaluate(() => window.a2Click)
    }
    if (Number.isFinite(sample.clickedEpochMs) && clock !== null && clock !== undefined) {
      sample.clickOffsetMs = sample.clickedEpochMs + clock.offsetMs - targetEpochMs
    }
    if (sample.clickedEpochMs === null) {
      sample.issue = { reason: 'missing_capture', stage: 'click', dispatch: options.dispatch }
      return
    }
    const deadline = sample.clickedEpochMs + timeout
    const completed = await limit(endpoint, Math.max(0, deadline - now()))
    sample.timedOut = completed === null || sample.issue?.reason === 'timeout' || sample.readyEpochMs > deadline
    if (sample.timedOut && sample.issue === undefined) sample.issue = { reason: 'timeout', stage: 'endpoint_deadline' }
  } catch (error) {
    sample.issue = browserIssue(error, 'click')
  } finally {
    if (requests !== undefined) await limit(requests.stop(), 500)
    if (scenario !== 'login' && sample.issue !== undefined && !page.isClosed()) {
      try {
        sample.lastVisibleFeedback = await limit(page.evaluate(() => {
          const regions = document.querySelectorAll('.analysis-progress .analysis-message[role=status], .el-message__content, .detail-error')
          const region = [...regions].find(item => item.checkVisibility({ visibilityProperty: true, opacityProperty: true }))
          return region?.textContent?.trim().slice(0, 160) ?? null
        }), 500)
      } catch {
        // This browser may have closed while the original outcome was being recorded.
        sample.lastVisibleFeedback = null
      }
    }
  }
}

function remember(stage, error) {
  report.errors.push({ reason: stage, errorType: error.name })
}

function watchDriverMemory(sample) {
  if (!watchingMemory || memoryStop !== null || browsers.length === 0 ||
      sample.hostAvailableBytes >= memoryReserveBytes(sample.hostTotalBytes)) return
  const condition = localTarget === null
    ? { reason: 'driver_preparation_memory_reserve', firstMissingAccount: preparingAccount }
    : { reason: 'driver_measurement_memory_reserve' }
  report.verificationFailures.push({ ...condition, sampleEpochMs: sample.sampleMs, availableBytes: sample.hostAvailableBytes })
  memoryStop = Promise.all(browsers.map(browser => browser.close().catch(error => remember('browser_cleanup_error', error))))
}

function requireMemoryHeadroom() {
  watchDriverMemory(samplers.driver.samples.at(-1))
  if (memoryStop !== null) throw new Error('HostMemoryReserveReached')
}

try {
  samplers.driver = startResourceSampler(options.python, process.pid, state.pid, watchDriverMemory)
  samplers.server = startResourceSampler(options.python, state.pid, process.pid)
  await Promise.all(Object.values(samplers).map(sampler => sampler.ready))
  const frontend = resolve(options.frontend)
  const require = createRequire(resolve(frontend, 'package.json'))
  const { preview } = await import(pathToFileURL(require.resolve('vite')).href)
  const { chromium } = await loadPlaywright(frontend)
  if (paced) proxyAgent = new Agent({ keepAlive: true })
  frontendServer = await preview({ configFile: false, root: frontend, logLevel: 'error', preview: {
    host: '127.0.0.1', port, strictPort: true, proxy: { '/api': paced ? { target: apiOrigin, agent: proxyAgent } : apiOrigin },
  } })
  for (let instance = 0; instance < browserCount; instance++) {
    const browser = await chromium.launch({ channel: 'chrome', headless: true })
    browsers.push(browser)
    requireMemoryHeadroom()
  }
  report.browser = browsers[0].version()
  assert.ok(browsers.every(browser => browser.version() === report.browser))

  const batchSize = paced ? 4 : 8
  for (let start = 0; start < accounts.length; start += batchSize) {
    preparingAccount = accounts[start].alias
    requireMemoryHeadroom()
    await Promise.all(attempts.slice(start, start + batchSize).map(async (_, offset) => {
      const index = start + offset
      try {
        await prepare(index)
      } catch (error) {
        const sample = attempts[index]
        const issue = browserIssue(error, sample.preparationStep ?? 'preparation')
        sample.issue = paced ? { ...issue, reason: 'missing_capture', preparationFailure: issue.reason } : issue
      }
    }))
    if (paced && start + batchSize < accounts.length) await delay(250)
  }
  preparingAccount = null
  requireMemoryHeadroom()
  if (paced) {
    const unprepared = unpreparedAccounts(accounts.map(account => account.alias), sessions, report.clocks)
    if (unprepared.length > 0) {
      report.verificationFailures.push({ reason: 'cohort_not_prepared', accounts: unprepared })
      throw new Error('CohortNotPrepared')
    }
  }
  if (browserCount > 1) {
    report.browserProcessTypes = await Promise.all(browsers.map(async browser => {
      const cdp = await browser.newBrowserCDPSession()
      try {
        const { processInfo } = await cdp.send('SystemInfo.getProcessInfo')
        return processInfo.map(({ id, type }) => ({ id, type }))
      } finally {
        await cdp.detach()
      }
    }))
  }
  const driverExchanges = []
  for (let i = 0; i < 5; i++) {
    const browserSentEpochMs = now()
    const response = await fetch(`${apiOrigin}/api/__a1/clock`, { signal: AbortSignal.timeout(5000) })
    const browserReceivedEpochMs = now()
    const clock = await response.json()
    assert.ok(response.ok && clock.runId === runId)
    driverExchanges.push({ browserSentEpochMs, browserReceivedEpochMs, ...clock })
  }
  report.driverClock = estimateClock(driverExchanges)
  const driverClock = report.driverClock.best
  if (driverClock === null) {
    report.verificationFailures.push({ reason: 'driver_clock_missing' })
    throw new Error('DriverClockMissing')
  }
  if (driverClock.uncertaintyMs > calibrationCriteria.maxClockUncertaintyMs) {
    report.verificationFailures.push({ reason: 'driver_clock_uncertainty', uncertaintyMs: driverClock.uncertaintyMs })
  }
  requireMemoryHeadroom()
  localTarget = now() + 3500
  targetEpochMs = localTarget + driverClock.offsetMs
  await Promise.all(attempts.map((_, index) => measure(sessions[index], index)))
  stoppedMs = now()
  if (memoryStop !== null) {
    await memoryStop
    throw new Error('HostMemoryReserveReached')
  }
  // Discard no initial outcome while allowing sampling, request callbacks, and clocks to settle.
  await delay(400)
  for (let start = 0; start < sessions.length; start += batchSize) {
    await Promise.all(sessions.slice(start, start + batchSize).map(async (session, offset) => {
      if (session?.target === undefined) return
      try {
        report.clocks[accounts[start + offset].alias].after = await browserClock(session.page)
      } catch (error) {
        remember('post_clock_unavailable', error)
      }
      const sample = attempts[start + offset]
      if (scenario === 'login') {
        try {
          Object.assign(sample.loginMilestones, await session.business.networkMilestones())
        } catch (error) {
          remember('login_milestones_unavailable', error)
        }
      }
      if (session.loginResources !== undefined) {
        try {
          sample.loginResources = await session.loginResources(sample)
        } catch (error) {
          remember('login_resources_unavailable', error)
        }
      }
    }))
  }
} catch (error) {
  remember('runner_error', error)
} finally {
  watchingMemory = false
  await Promise.all(browsers.map(browser => browser.close().catch(error => remember('browser_cleanup_error', error))))
  await frontendServer?.close().catch(error => remember('frontend_cleanup_error', error))
  proxyAgent?.destroy()
  await Promise.all(Object.values(samplers).map(sampler => sampler.stop().catch(error => remember('resource_sampler_error', error))))
  const endMs = stoppedMs ?? now()
  for (const [role, sampler] of Object.entries(samplers)) {
    report.preparationResources[role] = summarizeResources(sampler.samples.filter(row =>
      row.sampleMs >= preparingMs && (localTarget === null || row.sampleMs < localTarget - 400)))
    if (role === 'driver' && (!report.preparationResources[role].complete || report.preparationResources[role].saturated)) {
      report.verificationFailures.push({ reason: 'driver_preparation_resources', flags: report.preparationResources[role].flags })
    }
    report.resources[role] = summarizeResources(sampler.samples.filter(row =>
      row.sampleMs >= (localTarget ?? preparingMs) - 400 && row.sampleMs <= endMs + 400))
  }
  report.clickTiming = clickTiming(targetEpochMs, attempts)
  if (!report.clickTiming.verified) report.verificationFailures.push({ reason: 'dispatch_unsynchronized' })
  // Backend saturation is an observed workload outcome. A saturated driver can invalidate its measurements.
  report.verificationFailures.push(...businessRunFailures(report, accounts.map(account => account.alias))
    .filter(failure => failure.reason !== 'resource_saturation' || failure.role !== 'server'))
  let serverRequests = new Map()
  try {
    const log = await readFile(resolve(dir, 'server.jsonl'), 'utf8')
    const rows = log.slice(0, log.lastIndexOf('\n') + 1).trim().split(/\r?\n/).filter(Boolean).map(line => JSON.parse(line))
    report.timingEvidence.serverDetailedEvents = rows.length
    if (detailedTiming !== (rows.length > 0)) report.verificationFailures.push({ reason: 'server_timing_evidence_missing' })
    serverRequests = serverRequestTimings(rows)
  } catch (error) {
    remember('server_event_export_unavailable', error)
  }
  report.attempts = attempts.map(sample => comparisonAttempt(sample, detailedTiming, serverRequests))
  if (scenario === 'login') {
    const withinDeadline = report.attempts.filter(sample => sample.loginDeadlineMet).length
    const unverified = report.errors.length > 0 || report.verificationFailures.length > 0 ||
      report.attempts.some(sample => sample.outcome === 'missing_capture')
    report.loginAcceptance = { perAccountDeadlineMs: 1000, withinDeadline,
      status: unverified ? 'unverified' : withinDeadline === accounts.length ? 'met' : 'failed' }
  }
  try {
    await output.writeFile(`${JSON.stringify(report, null, 2)}\n`)
  } finally {
    await output.close()
  }
  await link(pending, options.output)
  await unlink(pending)
}

const successes = report.attempts.filter(sample => sample.outcome === 'usable').length
console.log(`${scenario} ${accounts.length} ${round}/${timingOrder} ${report.timing} ${successes}/${accounts.length}`)
if (report.errors.length > 0 || report.verificationFailures.length > 0 || successes !== accounts.length) process.exitCode = 1
