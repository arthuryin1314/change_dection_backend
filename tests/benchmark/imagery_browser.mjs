import assert from 'node:assert/strict'
import { open, writeFile } from 'node:fs/promises'
import { createRequire } from 'node:module'
import { freemem, totalmem } from 'node:os'
import { join, resolve } from 'node:path'
import { performance } from 'node:perf_hooks'
import { setTimeout as delay } from 'node:timers/promises'
import { pathToFileURL } from 'node:url'
import { estimateClock, loadPlaywright, openSession, probeBrowserClock } from './browser.mjs'
import { measuredClick, observeClassificationDraws, paintedClassification, paintedEpoch } from './business/page_timing.mjs'
import { fillLogin, loginCatalogReady, selectChangeInputs } from './business/pages.mjs'
import {
  acceptedReport, closeReportPreview, existingReport, previewReport, reportControls, reportQuery,
  reportResponse, selectReportUnit,
} from './business/pdf_reports.mjs'
import { clickTiming } from './business/comparison_result.mjs'
import { calibrationCriteria } from './calibration/criteria.mjs'
import { expectedHistoryId, historyDetailUrl } from './imagery_ui.mjs'
import { memoryReserveBytes, startResourceSampler, summarizeResources } from './measurement_resources.mjs'

process.stdin.setEncoding('utf8')
let input = ''
for await (const chunk of process.stdin) input += chunk
const fixture = JSON.parse(input)
const output = resolve(process.argv[2])
const frontend = resolve(fixture.frontend)
const origin = `http://127.0.0.1:${fixture.port}`
assert.match(fixture.apiOrigin, /^http:\/\/127\.0\.0\.1:\d+$/)
const isolation = await fetch(`${fixture.apiOrigin}/api/__a1/clock`, { signal: AbortSignal.timeout(5000), redirect: 'error' })
assert.equal((await isolation.json()).runId, fixture.runId)
const require = createRequire(join(frontend, 'package.json'))
const { preview } = await import(pathToFileURL(require.resolve('vite')).href)
const { chromium } = await loadPlaywright(frontend)
const now = () => performance.timeOrigin + performance.now()
const button = (page, name) => page.getByRole('button', { name, exact: true })
const changePath = '/api/change-results'
const history = '/changeDetection/change-history'
const report = { runId: fixture.runId, requests: [], attempts: [], clocks: {} }
const changeTimeout = 720_000

async function login(browser, account, sessionNumber = 1) {
  const session = await openSession(browser)
  const { context, page } = session
  const captured = new Map()
  let sequence = 0
  session.business = 'login'
  session.account = account
  page.setDefaultTimeout(20_000)
  await context.addInitScript(observeClassificationDraws)
  await context.route('https://t0.tianditu.gov.cn/**', route => route.abort())
  await context.route(`${origin}/api/**`, async route => {
    const request = route.request()
    const path = new URL(request.url()).pathname
    const id = `${fixture.runId}/${account.alias}/${session.business}/${sessionNumber}/${++sequence}`
    const row = { id, account: account.alias, business: session.business, method: request.method(), path,
      dispatchedEpochMs: now(), status: null, finishedEpochMs: null }
    captured.set(request, row)
    report.requests.push(row)
    await route.continue({ headers: { ...request.headers(), 'x-baseline-request': id } })
  })
  page.on('response', response => {
    const row = captured.get(response.request())
    if (row) {
      row.headersEpochMs = now()
      row.status = response.status()
      row.contentType = response.headers()['content-type']
      if (row.business.startsWith('task-progress-') && row.business !== 'task-progress-http-probe'
          && row.path === `${changePath}/${session.progressRequestId}`) {
        void captureProgress(page, response, row)
      }
    }
  })
  page.on('requestfinished', request => {
    const row = captured.get(request)
    if (row) {
      const timing = request.timing()
      if (timing.startTime > 0 && timing.requestStart >= 0) row.sentEpochMs = timing.startTime + timing.requestStart
      if (timing.startTime > 0 && timing.responseStart >= 0) row.firstByteEpochMs = timing.startTime + timing.responseStart
      const hasNetworkCompletion = timing.startTime > 0 && timing.responseEnd >= 0
      row.finishedEpochMs = hasNetworkCompletion ? timing.startTime + timing.responseEnd : now()
      row.completionClock = hasNetworkCompletion ? 'chromium_network' : 'driver_event'
    }
  })
  page.on('requestfailed', request => {
    const row = captured.get(request)
    if (row) {
      row.finishedEpochMs = now()
      row.failure = request.failure()?.errorText ?? 'network_failure'
    }
  })
  const receipt = page.waitForResponse(response => response.url() === `${origin}/api/users/login`)
  void receipt.catch(() => null)
  await page.goto(`${origin}/login`)
  await fillLogin(page, account)
  await button(page, '登录').click()
  const response = await receipt
  assert.equal(response.status(), 200)
  const { data } = await response.json()
  assert.equal(data.userInfo.id, account.id)
  const token = data.token
  await loginCatalogReady(page, origin, account)
  const clock = await probeBrowserClock(page, fixture.runId)
  assert.ok(clock.best !== null)
  report.clocks[`${account.alias}-${sessionNumber}`] = clock
  session.probeProgress = request => page.evaluate(async ({ request, token }) => {
    const result = await fetch(`/api/change-results/${request}`, {
      cache: 'no-store', headers: { Authorization: `Bearer ${token}` },
    })
    const { data } = await result.json()
    return { httpStatus: result.status, phase: data?.phase, status: data?.status, requestId: data?.request_id }
  }, { request, token })
  return session
}

async function attempt(session, business, operation) {
  session.business = business
  const sample = { account: session.account.alias, business, startedEpochMs: now() }
  report.attempts.push(sample)
  try {
    await operation(sample)
  } catch (error) {
    sample.failure = error.name
    sample.errorLocation = error.stack?.match(/imagery_browser\.mjs:\d+:\d+/)?.[0]
    if (!session.page.isClosed()) {
      try {
        const statuses = session.page.locator('[role=status]:visible, [role=alert]:visible')
        sample.lastVisibleStates = (await statuses.allTextContents()).map(value => value.trim()).filter(Boolean)
        await session.page.screenshot({ path: join(output, `${session.account.alias}-${business}.png`) })
      } catch (captureError) {
        sample.failureCaptureError = captureError.name
      }
    }
  } finally {
    sample.finishedEpochMs = now()
  }
  return sample
}

function historyRow(session) {
  return session.page.locator('.result-card').filter({ hasText: session.account.historyTitle })
}

async function downloadFile(page, trigger, target, prefix, sample, { timeout = 20_000, clickField = 'clickedEpochMs' } = {}) {
  const received = page.waitForEvent('download', { timeout })
  void received.catch(() => null)
  sample[clickField] = await measuredClick(trigger, page)
  const download = await received
  await download.saveAs(target)
  const file = await open(target, 'r')
  try {
    const signature = Buffer.alloc(prefix.length)
    await file.read(signature)
    assert.deepEqual(signature, prefix)
    sample.bytes = (await file.stat()).size
    sample.downloadCompletedEpochMs = now()
  } finally {
    await file.close()
  }
}

async function openHistory(session, mode) {
  await session.page.goto(historyDetailUrl(origin, session.account, mode))
}

function progressStatus(page) {
  return page.locator('.analysis-progress .analysis-message[role=status]')
}

async function captureProgress(page, response, row) {
  try {
    const { data } = await response.json()
    row.returnedProgress = { requestId: data.request_id, status: data.status, phase: data.phase }
    if (`${changePath}/${data.request_id}` !== row.path) row.progressCaptureError = 'identity_mismatch'
  } catch (error) {
    row.progressCaptureError = error.name
  }
  try {
    row.visibleEpochMs = await paintedEpoch(page)
    row.visibleProgress = await page.locator('.analysis-progress .analysis-message[role=status]:visible, [role=alert]:visible')
      .allTextContents()
  } catch (error) {
    row.visibleCaptureError = error.name
  }
}

async function startProgress(session, sample) {
  const { account, page } = session
  await selectChangeInputs(page, origin, account)
  const receipt = page.waitForResponse(response => response.request().method() === 'POST'
    && new URL(response.url()).pathname === changePath)
  void receipt.catch(() => null)
  sample.clickedEpochMs = await measuredClick(button(page, '开始检测'), page)
  const response = await receipt
  assert.equal(response.status(), 202)
  const { data } = await response.json()
  assert.equal(data.status, 'PROCESSING')
  session.progressRequestId = sample.requestId = data.request_id
  const status = progressStatus(page)
  await status.filter({ hasText: '正在处理两期分类结果' }).waitFor()
  sample.visibleProgress = await status.innerText()
  sample.readyEpochMs = await paintedEpoch(page)
}

function readWhileActive(reader, progress, condition) {
  progress.business = `task-progress-${condition}`
  let active = true
  const historyWork = attempt(reader, `history-${condition}`, async sample => {
    sample.visits = []
    while (active) {
      const visit = { startedEpochMs: now() }
      sample.visits.push(visit)
      await reader.page.goto(`${origin}${history}?mode=classification`)
      const card = historyRow(reader)
      await card.waitFor()
      visit.visibleHistory = (await card.innerText()).trim()
      visit.historyReadyEpochMs = await paintedEpoch(reader.page)
      visit.detailClickedEpochMs = await measuredClick(card, reader.page)
      await reader.page.waitForURL(url => url.searchParams.get('resultId') === expectedHistoryId(reader.account, 'classification'))
      const matrix = reader.page.getByRole('table').first()
      await matrix.waitFor()
      visit.detailReadyEpochMs = await paintedEpoch(reader.page)
      if (active) await delay(750)
    }
  })
  return async () => {
    active = false
    progress.business = 'task-progress-between-surveys'
    return historyWork
  }
}

async function pdf(session, sample, mode, { closeAndReopen = false, reader, progress, dispatch } = {}) {
  const { page } = session
  const controls = reportControls(page)
  const defaultReport = reportQuery(session.account, mode)
  const query = closeAndReopen ? { ...defaultReport, unit: 'm2' } : defaultReport
  if (closeAndReopen) {
    const firstUnit = reportResponse(page, 'GET', defaultReport)
    void firstUnit.catch(() => null)
    await controls.open.click()
    assert.equal((await existingReport(firstUnit)).status, 'ready')
    const secondUnit = reportResponse(page, 'GET', query)
    void secondUnit.catch(() => null)
    await selectReportUnit(page, controls.panel, '平方米')
    assert.equal(await existingReport(secondUnit), null)
  }
  const receipt = reportResponse(page, 'POST', query)
  void receipt.catch(() => null)
  let stopReading
  try {
    if (dispatch) {
      await delay(Math.max(0, dispatch.target - now()))
      await page.mouse.click(dispatch.box.x + dispatch.box.width / 2, dispatch.box.y + dispatch.box.height / 2)
      sample.clickedEpochMs = await page.evaluate(() => window.a2PdfTrustedClick)
      if (Number.isFinite(sample.clickedEpochMs)) {
        sample.clickOffsetMs = sample.clickedEpochMs + dispatch.browserOffset - dispatch.serverTarget
      }
    } else if (closeAndReopen) {
      stopReading = readWhileActive(reader, progress, 'during-pdf')
      sample.clickedEpochMs = await measuredClick(controls.submit, page)
    } else {
      sample.clickedEpochMs = await measuredClick(controls.open, page)
    }
    const accepted = await acceptedReport(receipt, query)
    sample.reportId = accepted.id
    sample.unit = accepted.unit
    sample.created = accepted.created
    sample.acceptedEpochMs = await paintedEpoch(page)
    if (closeAndReopen) {
      if (await controls.waiting.isVisible()) sample.waitingVisibleEpochMs = await paintedEpoch(page)
      sample.closedEpochMs = await measuredClick(controls.close, page)
      await controls.panel.waitFor({ state: 'hidden' })
      sample.reopenedEpochMs = await measuredClick(controls.open, page)
      const reopened = reportResponse(page, 'GET', query)
      void reopened.catch(() => null)
      await selectReportUnit(page, controls.panel, '平方米')
      await existingReport(reopened, accepted.id)
    }
    await previewReport(controls)
    sample.previewAndDownloadEpochMs = await paintedEpoch(page)
    await closeReportPreview(controls)
    const target = join(output, `${sample.business}${dispatch ? `-${sample.account}` : ''}.pdf`)
    await downloadFile(page, controls.download, target, Buffer.from('%PDF-'), sample, { clickField: 'exportClickedEpochMs' })
    await controls.close.click()
  } catch (error) {
    if (await controls.error.isVisible()) {
      sample.errorFeedback = { message: await controls.error.innerText(), visibleEpochMs: await paintedEpoch(page) }
    }
    throw error
  } finally {
    if (stopReading !== undefined) sample.readerOutcome = (await stopReading()).failure ?? 'success'
  }
  if (closeAndReopen) assert.equal(sample.readerOutcome, 'success')
}

async function pdfGroup(browser, mode) {
  const required = 10
  const accounts = fixture.accounts
  const business = `${mode}-pdf-ten`
  assert.equal(accounts.length, required)
  assert.equal(new Set(accounts.map(account => account.id)).size, required)
  assert.equal(new Set(accounts.map(account => reportQuery(account, mode).result_id)).size, required)
  const group = { business, expected: required, gaps: [], expectedReports: Object.fromEntries(
    accounts.map(account => [account.alias, reportQuery(account, mode)])), attempts: [] }
  report.pdfGroup = group
  function checkMemory() {
    if (freemem() < memoryReserveBytes(totalmem())) throw new Error('HostMemoryReserveReached')
  }
  const armed = []
  for (const account of accounts) {
    try {
      checkMemory()
      const session = await login(browser, account)
      await openHistory(session, mode)
      const buttonLocator = reportControls(session.page).open
      await buttonLocator.click({ trial: true })
      // The history detail starts map or binary preview reads. Finish this preparation before arming a new report.
      await session.page.waitForLoadState('networkidle', { timeout: 60_000 })
      await buttonLocator.evaluate(element => {
        window.a2PdfTrustedClick = null
        element.addEventListener('click', event => {
          if (event.isTrusted) window.a2PdfTrustedClick = performance.timeOrigin + event.timeStamp
        }, { capture: true, once: true })
      })
      const box = await buttonLocator.boundingBox()
      assert.ok(box)
      const clock = report.clocks[`${account.alias}-1`].best
      if (clock.uncertaintyMs > calibrationCriteria.maxClockUncertaintyMs) {
        group.gaps.push({ account: account.alias, reason: 'clock_uncertainty', milliseconds: clock.uncertaintyMs })
      }
      armed.push({ session, box, browserOffset: clock.offsetMs })
    } catch (error) {
      group.gaps.push({ account: account.alias, reason: 'preparation_failed', errorType: error.name })
      if (error.message === 'HostMemoryReserveReached') break
    }
  }
  if (armed.length !== required || group.gaps.length !== 0) {
    group.gaps.push({ reason: 'dispatch_not_started', prepared: armed.length })
    return
  }
  checkMemory()
  const clocks = []
  for (let round = 0; round < 5; round++) {
    const browserSentEpochMs = now()
    const response = await fetch(`${fixture.apiOrigin}/api/__a1/clock`, { signal: AbortSignal.timeout(5000), redirect: 'error' })
    const browserReceivedEpochMs = now()
    const clock = await response.json()
    assert.ok(response.ok && clock.runId === fixture.runId)
    clocks.push({ browserSentEpochMs, browserReceivedEpochMs, ...clock })
  }
  group.driverClock = estimateClock(clocks)
  if (!group.driverClock.best || group.driverClock.best.uncertaintyMs > calibrationCriteria.maxClockUncertaintyMs) {
    group.gaps.push({ reason: 'driver_clock_unverified' })
    return
  }
  const target = now() + 3500
  const serverTarget = target + group.driverClock.best.offsetMs
  group.driverTargetEpochMs = target
  let memoryStop
  const guard = setInterval(() => {
    if (memoryStop !== undefined || freemem() >= memoryReserveBytes(totalmem())) return
    group.gaps.push({ reason: 'driver_measurement_memory_reserve' })
    memoryStop = browser.close().catch(error => group.gaps.push({ reason: 'browser_cleanup', errorType: error.name }))
  }, 250)
  try {
    group.attempts = await Promise.all(armed.map(({ session, box, browserOffset }) => attempt(session, business,
      sample => pdf(session, sample, mode, { dispatch: { box, browserOffset, target, serverTarget } }))))
  } finally {
    clearInterval(guard)
    if (memoryStop !== undefined) await memoryStop
  }
  group.timing = clickTiming(serverTarget, group.attempts)
  if (!group.timing.verified) group.gaps.push({ reason: 'dispatch_missed_or_unsynchronized' })
}

async function artifactDownload(session, sample, kind) {
  const { page } = session
  const timeout = 1_805_000
  if (kind === 'zip') {
    const controls = page.locator('[aria-label="分类对比 ZIP"]')
    const submit = controls.getByRole('button', { name: '打包 ZIP', exact: true })
    const download = controls.getByRole('button', { name: '下载 ZIP', exact: true })
    await submit.or(download).waitFor({ timeout })
    if (await submit.isVisible()) {
      sample.clickedEpochMs = await measuredClick(submit, page)
      await download.waitFor({ timeout })
      sample.zipReadyEpochMs = now()
    }
    await downloadFile(page, download, join(output, `${sample.business}.zip`), Buffer.from([0x50, 0x4b, 3, 4]),
      sample, { timeout: 65_000, clickField: 'downloadClickedEpochMs' })
    sample.clickedEpochMs ??= sample.downloadClickedEpochMs
    return
  }
  await downloadFile(page, button(page, '导出矢量'), join(output, `${sample.business}.gpkg`),
    Buffer.from('SQLite format 3\0'), sample, { timeout })
}

async function existingMap(session, sample) {
  const { page, account } = session
  const route = `/api/identification-results/${account.classificationResultId}/render`
  await page.goto(`${origin}${history}?mode=classification`)
  sample.clickedEpochMs = await measuredClick(historyRow(session), page)
  await page.waitForURL(url => url.searchParams.get('resultId') === expectedHistoryId(account, 'classification'))
  sample.classificationTabClickedEpochMs = await measuredClick(button(page, '变化前分类'), page)
  page.setDefaultTimeout(65_000)
  try {
    const map = paintedClassification(page, route).then(draw => ({ draw }))
    const alert = page.getByRole('alert').filter({ hasText: '变化前分类加载失败' })
    const feedback = alert.waitFor().then(async () => ({ message: await alert.innerText(), visibleEpochMs: await paintedEpoch(page) }))
    const outcome = await Promise.race([map, feedback])
    if ('message' in outcome) {
      sample.errorFeedback = outcome
      throw new Error('ClassificationRenderFailed')
    }
    sample.draw = outcome.draw
  } finally {
    page.setDefaultTimeout(20_000)
  }
}

async function transitionMap(session, reader, sameOwner, sample) {
  const { page, account } = session
  await selectChangeInputs(page, origin, account)
  const reply = page.waitForResponse(response => response.request().method() === 'POST'
    && new URL(response.url()).pathname === changePath, { timeout: 120_000 })
  const visualizePath = /^\/api\/change-results\/[a-f0-9-]{36}\/artifacts\/(visualization\.png|legend\.json)$/
  const resource = filename => page.waitForResponse(response => {
    const match = visualizePath.exec(new URL(response.url()).pathname)
    return match?.[1] === filename
  }, { timeout: changeTimeout })
  const visualization = resource('visualization.png')
  const legend = resource('legend.json')
  // A failure in one observation must not leave a second pending rejection unhandled.
  void reply.catch(() => null)
  void visualization.catch(() => null)
  void legend.catch(() => null)
  sample.clickedEpochMs = await measuredClick(button(page, '开始检测'), page)
  const accepted = await reply
  assert.equal(accepted.status(), 202)
  sample.requestId = (await accepted.json()).data.request_id
  const generating = page.getByText('正在生成结果文件…', { exact: true })
  const matrix = page.locator('.matrix-result').getByRole('table')
  await generating.or(matrix).first().waitFor({ timeout: changeTimeout })
  const generatingVisible = await generating.isVisible()
  if (generatingVisible) sample.generatingVisibleEpochMs = await paintedEpoch(page)
  // Start with two accounts, then probe the actual owned file in a separate browser context.
  const overlap = generatingVisible
    ? attempt(reader, 'existing-map-during-transition', details => existingMap(reader, details))
      .then(async otherOwner => [otherOwner,
        await attempt(sameOwner, 'same-file-map-during-transition', details => existingMap(sameOwner, details))])
    : Promise.resolve([])
  if (!generatingVisible) sample.overlapMissing = 'generation_phase_not_observed'
  await matrix.waitFor({ timeout: changeTimeout })
  const unit = page.locator('.area-unit-control .el-select__wrapper')
  await unit.click({ trial: true })
  sample.matrixReadyEpochMs = await paintedEpoch(page)
  await unit.click()
  await page.getByRole('option', { name: '平方公里', exact: true }).click()
  await page.locator('.matrix-result .summary-card').getByText('平方公里', { exact: true }).waitFor()
  sample.unitSwitchReadyEpochMs = await paintedEpoch(page)
  const visualResponse = await visualization
  assert.equal(new URL(visualResponse.url()).pathname, `${changePath}/${sample.requestId}/artifacts/visualization.png`)
  assert.equal(visualResponse.status(), 200)
  await visualResponse.finished()
  const resourceTiming = visualResponse.request().timing()
  if (resourceTiming.startTime > 0 && resourceTiming.responseEnd >= 0) {
    sample.transitionPngEpochMs = resourceTiming.startTime + resourceTiming.responseEnd
  }
  await page.locator('.visualization-panel .map-frame').scrollIntoViewIfNeeded()
  const legendResponse = await legend
  assert.equal(new URL(legendResponse.url()).pathname, `${changePath}/${sample.requestId}/artifacts/legend.json`)
  assert.equal(legendResponse.status(), 200)
  const entries = (await legendResponse.json()).transitions
  if (entries.length > 0) {
    const colors = entries.map(item => Number.parseInt(item.color.slice(1), 16))
    await page.waitForFunction(expected => Array.from(document.querySelectorAll('.visualization-panel .map-frame canvas'))
      .some(canvas => {
        if (canvas.width === 0 || canvas.height === 0 || canvas.getBoundingClientRect().width === 0) return false
        const { data } = canvas.getContext('2d').getImageData(0, 0, canvas.width, canvas.height)
        const colors = new Set(expected)
        for (let pixel = 0; pixel < data.length; pixel += 4) {
          if (data[pixel + 3] > 0 && colors.has((data[pixel] << 16) | (data[pixel + 1] << 8) | data[pixel + 2])) return true
        }
        return false
      }), colors, { timeout: 30_000, polling: 250 })
    sample.transitionCanvasEpochMs = await paintedEpoch(page)
  } else {
    await page.getByText('检测完成，未发现变化（0 个图斑）', { exact: true }).waitFor()
    sample.noChangesVisibleEpochMs = await paintedEpoch(page)
  }
  sample.concurrentMaps = (await overlap).map(probe => ({ business: probe.business, failure: probe.failure ?? null }))
}

async function individualReports(browser, writer, reader) {
  const progress = await login(browser, { ...reader.account, beforeImageName: reader.account.beforeProgressImageName,
    afterImageName: reader.account.afterProgressImageName }, 3)
  const initial = await attempt(progress, 'task-progress-preparation', sample => startProgress(progress, sample))
  if (initial.failure !== undefined) throw new Error('ProgressFixtureNotReady')
  await attempt(reader, 'task-progress-http-probe', async sample => {
    sample.progress = await reader.probeProgress(progress.progressRequestId)
    assert.equal(sample.progress.requestId, progress.progressRequestId)
    assert.equal(sample.progress.httpStatus, 202)
    assert.equal(sample.progress.status, 'PROCESSING')
  })
  const stopIdle = readWhileActive(reader, progress, 'idle')
  await delay(3000)
  await stopIdle()
  await attempt(writer, 'classification-pdf-new', async sample => {
    await openHistory(writer, 'classification')
    await pdf(writer, sample, 'classification')
  })
  await attempt(writer, 'classification-pdf-close-reopen', async sample => {
    await openHistory(writer, 'classification')
    await pdf(writer, sample, 'classification',
      { closeAndReopen: true, reader, progress })
  })
  if (writer.account.binaryTaskId) await attempt(writer, 'binary-pdf-new', async sample => {
    await openHistory(writer, 'binary')
    await pdf(writer, sample, 'binary')
  })
  await progress.context.close()
}

async function individualScenarios(browser) {
  const [writer, reader] = await Promise.all(fixture.accounts.map(account => login(browser, account)))
  assert.notEqual(writer.account.id, reader.account.id)
  if (fixture.maps) await attempt(reader, 'existing-map-idle', sample => existingMap(reader, sample))
  if (fixture.reports) await individualReports(browser, writer, reader)
  if (fixture.maps) {
    const sameOwner = await login(browser, fixture.accounts[0], 2)
    const transition = await attempt(writer, 'transition-map-new', sample => transitionMap(writer, reader, sameOwner, sample))
    if (fixture.downloads && transition.matrixReadyEpochMs !== undefined) {
      await attempt(writer, 'zip-current', sample => artifactDownload(writer, sample, 'zip'))
    }
  }
  if (fixture.downloads) {
    await attempt(writer, 'zip-history', async sample => {
      await openHistory(writer, 'classification')
      await artifactDownload(writer, sample, 'zip')
    })
    await attempt(writer, 'vector-history', sample => artifactDownload(writer, sample, 'vector'))
  }
}

let browser
let frontendServer
const samplers = {}
try {
  if (fixture.resourcePython) {
    samplers.driver = startResourceSampler(fixture.resourcePython, process.pid)
    samplers.server = startResourceSampler(fixture.resourcePython, fixture.serverPid, process.pid)
    await Promise.all(Object.values(samplers).map(sampler => sampler.ready))
  }
  frontendServer = await preview({ configFile: false, root: frontend, logLevel: 'error', preview: {
    host: '127.0.0.1', port: fixture.port, strictPort: true, proxy: { '/api': fixture.apiOrigin },
  } })
  browser = await chromium.launch({ channel: 'chrome', headless: true })
  report.browser = browser.version()
  if (fixture.reportGroup) await pdfGroup(browser, fixture.reportGroup)
  else await individualScenarios(browser)
} catch (error) {
  report.setupFailure = { type: error.name, location: error.stack?.match(/imagery_browser\.mjs:\d+:\d+/)?.[0] }
} finally {
  await browser?.close()
  await frontendServer?.close()
  await Promise.all(Object.values(samplers).map(sampler => sampler.stop()))
  report.resources = Object.fromEntries(Object.entries(samplers).map(([role, sampler]) => [role, summarizeResources(sampler.samples)]))
  if (report.pdfGroup) {
    const from = report.pdfGroup.driverTargetEpochMs
    const resources = summarizeResources((samplers.driver?.samples ?? []).filter(sample => sample.sampleMs >= from))
    if (!resources.complete || resources.saturated) {
      report.pdfGroup.gaps.push({ reason: 'driver_resources_unverified', flags: resources.flags })
    }
  }
  await writeFile(join(output, 'browser.json'), `${JSON.stringify(report, null, 2)}\n`, { flag: 'wx' })
}
process.exitCode = report.setupFailure || report.attempts.some(sample => sample.failure) || report.pdfGroup?.gaps.length ? 1 : 0
