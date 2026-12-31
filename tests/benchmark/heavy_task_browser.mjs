import assert from 'node:assert/strict'
import { createHash } from 'node:crypto'
import { open, readFile, writeFile } from 'node:fs/promises'
import { Agent } from 'node:http'
import { createRequire } from 'node:module'
import { join } from 'node:path'
import { setTimeout as delay } from 'node:timers/promises'
import { pathToFileURL } from 'node:url'

import { loadPlaywright, openSession, probeBrowserClock } from './browser.mjs'
import { measuredClick, observeClassificationDraws, paintedClassification, paintedEpoch } from './business/page_timing.mjs'
import { fillLogin, loginCatalogReady, selectChangeInputs } from './business/pages.mjs'
import {
  acceptedReport, closeReportPreview, existingReport, previewReport, reportControls, reportEndpoint,
  reportQuery, reportResponse,
} from './business/pdf_reports.mjs'
import { historyDetailUrl } from './imagery_ui.mjs'
import { startResourceSampler, summarizeResources } from './measurement_resources.mjs'

process.stdin.setEncoding('utf8')
let input = ''
for await (const chunk of process.stdin) input += chunk
const fixture = JSON.parse(input)
const output = process.argv[2]
const origin = `http://127.0.0.1:${fixture.port}`
const [writerAccount, readerAccount] = fixture.accounts
const report = { runId: fixture.runId, samples: [], requests: [], display: [], operations: [], failures: [],
  driverSha256: createHash('sha256').update(await readFile(new URL(import.meta.url))).digest('hex') }
const button = (page, name) => page.getByRole('button', { name, exact: true })
const now = () => Date.now()
const changePath = '/api/change-results'
const historyPage = '/changeDetection/change-history?mode=classification'
const historyPath = `${changePath}/history/unified`
const readerMapPath = `/api/identification-results/${readerAccount.beforeResult}/render`
const pendingPhases = ['WAITING_BEFORE', 'ENSURING_BEFORE', 'ENSURING_AFTER']
let sequence = 0

async function checkIsolation() {
  assert.match(fixture.apiOrigin, /^http:\/\/127\.0\.0\.1:[1-9]\d{0,4}$/)
  const response = await fetch(`${fixture.apiOrigin}/api/__a1/clock`, { signal: AbortSignal.timeout(5000), redirect: 'error' })
  assert.equal((await response.json()).runId, fixture.runId)
  assert.equal(fixture.accounts.length, 2)
  assert.notEqual(writerAccount.id, readerAccount.id)
}

function displayProbe() {
  let previous = ''
  window.setInterval(() => {
    const dialogs = Array.from(document.querySelectorAll('[role=dialog]')).filter(dialog => dialog.checkVisibility())
    const text = dialogs.flatMap(dialog => Array.from(dialog.querySelectorAll('[role=status], [role=alert]')))
      .filter(element => element.checkVisibility()).map(element => element.textContent.trim()).filter(Boolean).join(' / ')
    const legacy = dialogs.map(dialog => dialog.querySelector('.el-progress')?.closest('.el-form-item')?.textContent.trim())
      .filter(Boolean).join(' / ')
    const state = text || legacy
    if (state !== previous) {
      previous = state
      if (state) window.a6Display({ at: Date.now(), text: state }).catch(() => {})
    }
  }, 70)
}

async function login(browser, account, drawsMap = false) {
  const { context, page } = await openSession(browser)
  await context.setExtraHTTPHeaders({ 'x-a6-actor': account.alias })
  if (drawsMap) {
    await context.route('https://*.tianditu.gov.cn/**', route => route.abort())
    await context.addInitScript(observeClassificationDraws)
  }
  if (account === writerAccount) {
    await context.exposeBinding('a6Display', (source, state) => {
      report.display.push({ ...state, page: source.page.url().split(origin)[1] })
    })
    await context.addInitScript(displayProbe)
  }
  const captured = new Map()
  context.on('request', request => {
    if (!request.url().startsWith(`${origin}/api/`)) return
    const path = new URL(request.url()).pathname
    const method = request.method()
    if (/\/uploads\/[^/]+\/chunks\/\d+$/.test(path)) return
    const business = path === reportEndpoint || path.startsWith(`${reportEndpoint}/`) ? 'report'
      : method === 'POST' && path === '/api/images' ? 'merge'
        : path.startsWith('/api/heavy-tasks/') ? 'queue'
          : path === historyPath ? 'history' : path === readerMapPath ? 'map' : 'other'
    const id = `${fixture.runId}/${account.alias}/${business}/1/${++sequence}`
    const row = { id, method, path, business, requestAt: now(), taskId: request.headers()['x-heavy-task-id'] }
    report.requests.push(row)
    captured.set(request, row)
  })
  context.on('response', response => {
    const row = captured.get(response.request())
    if (row) {
      row.status = response.status()
      if (row.business === 'queue' && response.ok()) {
        void response.json().then(body => { row.queue = body.data }).catch(() => {})
      }
    }
  })
  context.on('requestfinished', request => {
    const row = captured.get(request)
    if (row) {
      row.finishedAt = now()
      captured.delete(request)
    }
  })
  context.on('requestfailed', request => {
    const row = captured.get(request)
    if (row) {
      row.finishedAt = now()
      row.failure = request.failure()?.errorText
      captured.delete(request)
    }
  })
  const receipt = page.waitForResponse(response => response.url() === `${origin}/api/users/login`)
  await page.goto(`${origin}/login`)
  await fillLogin(page, account)
  await button(page, '登录').click()
  const response = await receipt
  const { data } = await response.json()
  assert.ok(response.ok() && data.userInfo.id === account.id)
  await loginCatalogReady(page, origin, account)
  const clock = await probeBrowserClock(page, fixture.runId)
  assert.ok(clock.best, 'Cannot correlate browser and server time')
  report.operations.push({ step: 'login', account: account.alias, clock: clock.best })
  return { context, page, account, token: data.token }
}

async function startProgress(reader) {
  const account = { ...reader.account, beforeImageName: reader.account.beforeProgressImageName,
    afterImageName: reader.account.afterProgressImageName }
  const page = await reader.context.newPage()
  await selectChangeInputs(page, origin, account)
  const [response] = await Promise.all([
    page.waitForResponse(item => item.request().method() === 'POST' && new URL(item.url()).pathname === changePath),
    button(page, '开始检测').click(),
  ])
  const { data } = await response.json()
  assert.equal(response.status(), 202)
  assert.equal(data.status, 'PROCESSING')
  const progress = page.locator('.analysis-progress .analysis-message[role=status]')
    .filter({ hasText: '正在处理两期分类结果' })
  await progress.waitFor()
  report.operations.push({ step: 'progress-open', text: await progress.innerText() })
  const requestId = data.request_id
  const active = new Map()
  const pending = new Set()
  const progressPath = `${changePath}/${requestId}`
  function started(request) {
    if (new URL(request.url()).pathname !== progressPath) return
    const row = { kind: 'progress-page', started: now() }
    active.set(request, row)
    report.samples.push(row)
  }
  function record(response) {
    const request = response.request()
    const sample = active.get(request)
    if (sample === undefined) return
    active.delete(request)
    sample.status = response.status()
    if (request.timing().startTime > 0) sample.started = request.timing().startTime
    const measured = (async () => {
      try {
        const { data: state } = await response.json()
        assert.equal(state.request_id, requestId)
        assert.equal(state.status, 'PROCESSING')
        assert.ok(pendingPhases.includes(state.phase))
        Object.assign(sample, { requestId: state.request_id, taskStatus: state.status, phase: state.phase })
        await progress.waitFor()
        sample.visibleProgress = await progress.innerText()
        sample.finished = await paintedEpoch(page)
      } catch (error) {
        sample.finished = now()
        sample.failure = error.name
      }
    })()
    pending.add(measured)
    void measured.finally(() => pending.delete(measured))
  }
  function failed(request) {
    const sample = active.get(request)
    if (sample === undefined) return
    active.delete(request)
    Object.assign(sample, { finished: now(), failure: request.failure()?.errorText ?? 'request_failed' })
  }
  page.on('request', started)
  page.on('response', record)
  page.on('requestfailed', failed)
  return { requestId, async close() {
    page.off('request', started)
    await Promise.allSettled([...active.keys()].map(request => request.response()))
    await Promise.all(pending)
    page.off('response', record)
    await page.close()
    for (const sample of active.values()) Object.assign(sample, { finished: now(), failure: 'missing_receipt' })
  } }
}

async function sampleQueries(page, reader, requestId) {
  const rows = await page.evaluate(async ({ targets, token, requestId, historyId, expectedPhases }) => Promise.all(targets.map(async ([kind, path]) => {
    const started = Date.now()
    let status
    let failure
    let progress
    try {
      const response = await fetch(path, { cache: 'no-store', headers: { Authorization: `Bearer ${token}` },
        signal: AbortSignal.timeout(5000), redirect: 'error' })
      status = response.status
      const { data } = await response.json()
      if (kind === 'progress') {
        if (data?.request_id === requestId) progress = { requestId, taskStatus: data.status, phase: data.phase }
        if (progress?.taskStatus !== 'PROCESSING' || !expectedPhases.includes(progress.phase)) failure = 'unexpected_progress'
      } else if (!data?.items?.some(row => String(row.result_id) === String(historyId))) {
        failure = 'unexpected_result'
      }
    } catch (error) {
      failure = error.name
    }
    return { kind, started, finished: Date.now(), status, failure, ...progress }
  })), { targets: [['history', `${historyPath}?mode=classification`], ['progress', `${changePath}/${requestId}`]],
    token: reader.token, requestId, historyId: reader.account.historyResultId, expectedPhases: pendingPhases })
  report.samples.push(...rows)
  return rows
}

async function sampleMap(reader) {
  const page = reader.page
  const row = { kind: 'map', prepared: now() }
  const list = { kind: 'history-page', started: row.prepared }
  report.samples.push(row)
  report.samples.push(list)
  try {
    await page.bringToFront()
    const historyReceipt = page.waitForResponse(response => new URL(response.url()).pathname === historyPath)
    void historyReceipt.catch(() => null)
    await page.goto(origin + historyPage, { waitUntil: 'domcontentloaded' })
    const response = await historyReceipt
    list.status = response.status()
    assert.ok(response.ok(), 'History list HTTP request failed')
    const card = page.locator('.result-card').filter({ hasText: reader.account.historyTitle })
    await card.waitFor()
    list.finished = await paintedEpoch(page)
    row.started = await measuredClick(card, page)
    await page.waitForURL(url => url.searchParams.get('resultId') === String(reader.account.historyResultId))
    const tab = await measuredClick(button(page, '变化前分类'), page)
    const draw = await paintedClassification(page, readerMapPath, { drawnAfter: tab })
    Object.assign(row, { status: 200, finished: draw.readyEpochMs, draw })
  } catch (error) {
    if (list.finished === undefined) Object.assign(list, { finished: now(), failure: error.name })
    row.started ??= row.prepared
    row.finished = now()
    row.failure = error.message.split('\n')[0]
  }
}

function keepSampling(operation, interval) {
  let active = true
  const work = (async () => {
    while (active) {
      await operation()
      await delay(interval)
    }
  })()
  work.catch(() => { active = false })
  return async () => { active = false; await work }
}

async function openReport(page, step, originalId) {
  const controls = reportControls(page)
  const query = reportQuery(writerAccount, 'classification')
  const first = originalId === undefined
  const receipt = reportResponse(page, first ? 'POST' : 'GET', query)
  void receipt.catch(() => null)
  const clicked = await measuredClick(controls.open, page)
  const item = first ? await acceptedReport(receipt, query) : await existingReport(receipt, originalId)
  await controls.panel.waitFor()
  const row = { step, clicked, opened: now(), reportId: item.id, status: item.status, created: first }
  report.operations.push(row)
  return { page, controls, row }
}

async function downloadReport({ page, controls, row }, filename) {
  await previewReport(controls)
  row.previewAndDownloadReady = await paintedEpoch(page)
  await closeReportPreview(controls)
  const [download] = await Promise.all([page.waitForEvent('download'), controls.download.click()])
  const target = join(output, filename)
  await download.saveAs(target)
  const file = await open(target)
  try {
    const header = Buffer.alloc(5)
    await file.read(header)
    assert.equal(header.toString(), '%PDF-')
    row.bytes = (await file.stat()).size
    row.finished = now()
  } finally {
    await file.close()
  }
  await controls.close.click()
}

async function reportScenarios(writer) {
  const page = writer.page
  const other = await writer.context.newPage()
  const detail = historyDetailUrl(origin, writer.account, 'classification')
  await Promise.all([page.goto(detail), other.goto(detail)])
  const first = await openReport(page, 'report-open')
  const originalId = first.row.reportId
  const waiting = await openReport(other, 'report-second-tab', originalId)
  await delay(1100)
  first.row.closed = await measuredClick(first.controls.close, page)
  await first.controls.panel.waitFor({ state: 'hidden' })
  const reopened = await openReport(page, 'report-reopened', originalId)
  waiting.row.navigated = now()
  await other.goto(`${origin}/database`)
  await other.goto(origin + historyPage)
  await other.locator('.result-card').filter({ hasText: writer.account.historyTitle }).click()
  await other.waitForURL(url => url.searchParams.get('resultId') === String(writer.account.historyResultId))
  const retry = await openReport(other, 'report-from-history-after-navigation', originalId)
  await Promise.all([downloadReport(reopened, 'reopened.pdf'), downloadReport(retry, 'history-retry.pdf')])
  const fingerprints = await Promise.all(['reopened.pdf', 'history-retry.pdf'].map(async filename =>
    createHash('sha256').update(await readFile(join(output, filename))).digest('hex')))
  assert.equal(fingerprints[0], fingerprints[1])
  await other.close()
}

async function uploadScenario(writer) {
  const page = writer.page
  const imageName = 'A6 整图上传'
  await page.goto(`${origin}/database`)
  await button(page, '上传影像').click()
  const dialog = page.getByRole('dialog', { name: '上传影像' })
  for (const [name, value] of [['影像名称', imageName], ['影像分辨率', fixture.upload_resolution],
    ['卫星名称', 'A6 隔离整图'], ['影像类型', 'RGB'], ['区域代码', '320612']]) {
    await dialog.locator('.el-form-item').filter({ hasText: name }).locator('input').fill(value)
  }
  const date = dialog.getByPlaceholder('请选择日期', { exact: true })
  await date.fill(fixture.upload_date)
  await date.press('Tab')
  await dialog.locator('input[type=file][accept=".tif,.tiff"]').setInputFiles(fixture.upload)
  const problem = page.locator('.el-message--error, .el-message--warning').first()
  const [outcome] = await Promise.all([
    Promise.race([
      page.waitForResponse(item => item.request().method() === 'POST' && new URL(item.url()).pathname === '/api/images',
        { timeout: 300_000 }).then(response => ({ response })),
      problem.waitFor({ timeout: 300_000 }).then(() => problem.innerText()).then(error => ({ error })),
    ]),
    button(dialog, '确认').click(),
  ])
  assert.ok('response' in outcome, outcome.error)
  const { response } = outcome
  const body = await response.json()
  assert.ok(response.ok() && body.data?.image_name === imageName, `Upload receipt ${response.status()} ${body.message}`)
  await page.getByRole('cell', { name: imageName, exact: true }).waitFor()
  report.operations.push({ step: 'upload-visible-in-catalog', finished: now(), status: response.status() })
}

await checkIsolation()
const require = createRequire(join(fixture.frontend, 'package.json'))
const { preview } = await import(pathToFileURL(require.resolve('vite')).href)
const { chromium } = await loadPlaywright(fixture.frontend)
const proxyAgent = new Agent({ keepAlive: true })
const staticServer = await preview({ root: fixture.frontend, configFile: false, build: { outDir: fixture.dist },
  preview: { host: '127.0.0.1', port: fixture.port, strictPort: true,
    proxy: { '/api': { target: fixture.apiOrigin, agent: proxyAgent } } } })
let browser
let progressBrowser
let writerBrowser
const browserOptions = { channel: 'chrome', headless: true, args: [
  '--disable-backgrounding-occluded-windows', '--disable-renderer-backgrounding', '--disable-background-timer-throttling',
  '--host-resolver-rules=MAP *.tianditu.gov.cn ~NOTFOUND',
] }
const sampler = startResourceSampler(fixture.resource_python, process.pid)
let step = 'login'
try {
  await sampler.ready
  browser = await chromium.launch(browserOptions)
  progressBrowser = await chromium.launch(browserOptions)
  writerBrowser = await chromium.launch(browserOptions)
  report.browser = browser.version()
  const writer = await login(writerBrowser, writerAccount)
  const reader = await login(browser, readerAccount, true)
  const progressReader = await login(progressBrowser, readerAccount)
  step = 'progress'
  const { requestId, close: closeProgress } = await startProgress(progressReader)
  await progressReader.page.close()
  const probe = await reader.context.newPage()
  await probe.goto(`${origin}/api/__a1/clock`)
  const warmup = await sampleQueries(probe, reader, requestId)
  assert.deepEqual(warmup.map(({ status, failure }) => [status, failure]), [[200, undefined], [202, undefined]])
  await sampleMap(reader)
  step = 'idle'
  const start = now()
  const stopQueries = keepSampling(() => sampleQueries(probe, reader, requestId), 175)
  const stopMaps = keepSampling(() => sampleMap(reader), 100)
  try {
    await delay(10000)
    report.idle = [start, now()]
    step = 'report'
    await reportScenarios(writer)
    step = 'upload'
    await uploadScenario(writer)
    await delay(1500)
  } finally {
    await Promise.all([stopQueries(), stopMaps()])
    await closeProgress()
  }
} catch (error) {
  report.failures.push({ step, message: error.message.split('\n')[0], type: error.name })
  process.exitCode = 1
} finally {
  await Promise.all([browser?.close(), progressBrowser?.close(), writerBrowser?.close()])
  proxyAgent.destroy()
  await new Promise(resolve => staticServer.httpServer.close(resolve))
  await sampler.stop()
  report.driverResources = summarizeResources(sampler.samples)
  await writeFile(join(output, 'browser.json'), `${JSON.stringify(report, null, 2)}\n`)
}
