import { strict as assert } from 'node:assert'
import { open, readFile, stat } from 'node:fs/promises'
import { createRequire } from 'node:module'
import { dirname, resolve } from 'node:path'
import { pathToFileURL } from 'node:url'
import { parseArgs } from 'node:util'
import { estimateClock, loadPlaywright, openSession } from '../browser.mjs'
import { startResourceSampler, summarizeResources } from '../measurement_resources.mjs'
import { observeClassificationDraws, paintedEpoch } from './page_timing.mjs'
import { classificationSubmission, historicalClassification, login } from './pages.mjs'
import { businessRunFailures, matchesBusinessOutcome, summarizeAttempt } from './report.mjs'
import { observeRequests } from './requests.mjs'

const { values: options } = parseArgs({ options: {
  fixture: { type: 'string' }, output: { type: 'string' },
  frontend: { type: 'string', default: resolve(import.meta.dirname, '../../../../change_detection') },
  port: { type: 'string', default: '5258' }, anomalies: { type: 'boolean', default: false },
  python: { type: 'string', default: 'python' },
} })
if (!options.fixture || !options.output) throw new Error('Provide --fixture and --output')
const fixture = JSON.parse(await readFile(options.fixture, 'utf8'))
const safePort = port => Number.isSafeInteger(Number(port)) && Number(port) > 1023 && Number(port) <= 65_535
assert.ok(/^http:\/\/127\.0\.0\.1:\d+$/.test(fixture.apiOrigin) && safePort(new URL(fixture.apiOrigin).port))
assert.match(fixture.runId, /^[a-z0-9-]{4,64}$/i)
assert.ok(safePort(options.port))
const accounts = ['u001', 'u002'].map(alias => fixture.accounts.find(account => account.alias === alias))
for (const item of accounts) {
  assert.ok(item, 'The isolated fixture is missing a business test account')
  assert.ok(/^u\d{3}$/.test(item.alias) && /^\d{11}$/.test(item.phone) && typeof item.password === 'string')
  assert.ok(Number.isSafeInteger(item.id) && typeof item.ownerImageName === 'string')
}
const [submitter, reader] = accounts
assert.notEqual(submitter.id, reader.id)
assert.notEqual(submitter.alias, reader.alias)
assert.notEqual(submitter.phone, reader.phone)
assert.notEqual(submitter.ownerImageName, reader.ownerImageName)
assert.ok([submitter.modelLabel, submitter.beforeImageName, submitter.afterImageName, reader.historyTitle]
  .every(value => typeof value === 'string' && value.length > 0))
assert.ok(Number.isSafeInteger(reader.historyResultId) && /^[a-f0-9]{32}$/.test(reader.classificationResultId))

const apiClock = `${fixture.apiOrigin}/api/__a1/clock`
const isolation = await fetch(apiClock, { redirect: 'error', signal: AbortSignal.timeout(5000) })
assert.ok(isolation.ok && (await isolation.json()).runId === fixture.runId, 'API did not confirm the isolated runId')
const state = JSON.parse(await readFile(resolve(dirname(options.fixture), 'state.json'), 'utf8'))
assert.ok(state.runId === fixture.runId && Number.isSafeInteger(state.pid) && state.pid > 0)
const frontend = resolve(options.frontend)
assert.ok((await stat(resolve(frontend, 'dist/index.html'))).isFile(), 'Build the frontend before starting')
const require = createRequire(resolve(frontend, 'package.json'))
const { preview } = await import(pathToFileURL(require.resolve('vite')).href)
const { chromium } = await loadPlaywright(frontend)
const origin = `http://127.0.0.1:${options.port}`
const marker = await open(resolve(dirname(options.fixture), 'business-started'), 'wx')
try {
  await marker.writeFile(`${new Date().toISOString()}\n`)
} finally {
  await marker.close()
}
const output = await open(options.output, 'wx')
const samples = []
const report = { runId: fixture.runId, browser: null, capturedUtc: new Date().toISOString(),
  clocks: {}, loginPage: {}, attempts: [], errors: [], historyBasemap: 'external_tiles_blocked' }
let frontendServer
let browser
const samplers = {}

function driverError(item) {
  return { name: item.name, location: item.stack?.match(/\bbusiness[/\\][a-z_]+\.mjs:\d+:\d+/)?.[0] ?? null,
  browserDiagnostic: item.message?.match(/\b(?:A1_DRAW_[A-Z_]+|(?:TypeError|ReferenceError|SecurityError): [a-zA-Z][a-zA-Z '().]{0,88})/)?.[0] ?? null }
}

async function clock(page) {
  const exchanges = await page.evaluate(async runId => {
    const now = () => performance.timeOrigin + performance.now()
    const measured = []
    for (let sample = 0; sample < 5; sample++) {
      const browserSentEpochMs = now()
      const response = await fetch('/api/__a1/clock', { cache: 'no-store', redirect: 'error' })
      const browserReceivedEpochMs = now()
      const data = await response.json()
      if (!response.ok || data.runId !== runId) throw new Error('Frontend proxy is not connected to this isolated run')
      measured.push({ browserSentEpochMs, browserReceivedEpochMs, ...data })
    }
    return measured
  }, fixture.runId)
  const estimate = estimateClock(exchanges)
  assert.ok(estimate.best !== null, 'No valid browser/server clock exchange')
  return estimate
}

async function startSession(account) {
  const { context, page } = await openSession(browser)
  page.setDefaultTimeout(15_000)
  if (account === reader) {
    await context.addInitScript(observeClassificationDraws)
    await context.route('https://t0.tianditu.gov.cn/**', route => route.abort())
  }
  await page.goto(`${origin}/login`)
  await page.getByRole('button', { name: '登录', exact: true }).click({ trial: true })
  const navigationEpochMs = await page.evaluate(() => performance.timeOrigin)
  const readyEpochMs = await paintedEpoch(page)
  report.loginPage[account.alias] = { navigationEpochMs, readyEpochMs, elapsedMs: readyEpochMs - navigationEpochMs }
  report.clocks[account.alias] = { before: await clock(page) }
  const requests = await observeRequests(page, origin)
  return {
    page, context, account, origin, captureFailures: options.anomalies,
    async attempt(business, round, settings, action) {
      const sample = { runId: fixture.runId, account: account.alias, business, round,
        clickedEpochMs: null, readyEpochMs: null, requests: [], required: settings.required }
      if (settings.injection !== undefined) sample.injection = settings.injection
      if (settings.wrongIdentity !== undefined) sample.injectedIdentity = String(settings.wrongIdentity)
      samples.push(sample)
      const primary = requests.start(sample, settings)
      try {
        await action(sample, primary)
      } catch (error) {
        sample.driverError = driverError(error)
      } finally {
        await requests.stop()
      }
      return sample
    },
  }
}

try {
  samplers.driver = startResourceSampler(options.python, process.pid, state.pid)
  samplers.server = startResourceSampler(options.python, state.pid, process.pid)
  await Promise.all(Object.values(samplers).map(sampler => sampler.ready))
  frontendServer = await preview({ configFile: false, root: frontend, logLevel: 'error', preview: {
    host: '127.0.0.1', port: Number(options.port), strictPort: true, proxy: { '/api': fixture.apiOrigin },
  } })
  browser = await chromium.launch({ channel: 'chrome', headless: true })
  report.browser = browser.version()
  const sessions = await Promise.all(accounts.map(startSession))
  const cases = await Promise.allSettled(sessions.map(async (session, index) => {
    try {
      const loggedIn = await login(session, accounts[1 - index])
      if (loggedIn.driverError !== undefined || loggedIn.readyEpochMs === null) return
      if (index === 0) await classificationSubmission(session)
      else await historicalClassification(session)
      report.clocks[session.account.alias].after = await clock(session.page)
    } finally {
      await session.context.close()
    }
  }))
  for (const [index, item] of cases.entries()) {
    if (item.status === 'rejected') report.errors.push({ account: accounts[index].alias, ...driverError(item.reason) })
  }
} catch (error) {
  report.errors.push(driverError(error))
} finally {
  await browser?.close()
  await frontendServer?.close()
  await Promise.all(Object.values(samplers).map(sampler => sampler.stop()))
  report.resources = Object.fromEntries(Object.entries(samplers).map(([role, sampler]) => [role, summarizeResources(sampler.samples)]))
  report.verificationFailures = businessRunFailures(report, accounts.map(account => account.alias))
  try {
    const serverLog = await readFile(resolve(dirname(options.fixture), 'server.jsonl'), 'utf8')
    const serverEvents = serverLog.slice(0, serverLog.lastIndexOf('\n') + 1).trimEnd().split(/\r?\n/)
      .map(line => JSON.parse(line)).filter(row => row.runId === fixture.runId)
    const finished = new Map()
    for (const row of serverEvents) {
      if (row.event === 'response_sent') finished.set(row.requestId, row)
    }
    for (const sample of samples) {
      for (const request of sample.requests) {
        const server = finished.get(request.id)
        if (server !== undefined) request.serverResponse = {
          status: server.httpStatus, serverEpochMs: server.serverEpochMs, bytes: server.bytes,
        }
      }
      report.attempts.push(summarizeAttempt(sample, finished, serverEvents))
    }
  } catch (error) {
    report.errors.push(driverError(error))
    report.attempts = samples.map(sample => summarizeAttempt(sample, new Set()))
  }
  try {
    await output.writeFile(`${JSON.stringify(report, null, 2)}\n`)
  } finally {
    await output.close()
  }
}

const expected = new Map([
  [`${submitter.alias}/login/1`, 'usable'], [`${reader.alias}/login/1`, 'usable'],
  [`${submitter.alias}/classification-submit/1`, 'usable'], [`${reader.alias}/history-classification/1`, 'usable'],
])
if (options.anomalies) {
  for (const [key, outcome] of [['history-timeout/1', 'timeout'], ['history-missing/1', 'missing_capture'],
    ['history-retry/1', 'request_failed'], ['history-retry/2', 'usable'], ['history-wrong-id/1', 'wrong_identity']]) {
    expected.set(`${reader.alias}/${key}`, outcome)
  }
}
for (const attempt of report.attempts) {
  const key = `${attempt.account}/${attempt.business}/${attempt.round}`
  const matched = matchesBusinessOutcome(attempt, expected.get(key))
  console.log(`${key} ${attempt.outcome}${matched ? '' : ' (unverified)'}`)
  if (matched) expected.delete(key)
}
if (report.errors.length > 0 || expected.size > 0 || report.verificationFailures.length > 0) {
  console.error('Browser business verification incomplete. See the exported JSON for the affected stage.')
  process.exitCode = 1
}
