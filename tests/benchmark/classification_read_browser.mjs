import assert from 'node:assert/strict'
import { readFile, stat, writeFile } from 'node:fs/promises'
import { createRequire } from 'node:module'
import { dirname, resolve } from 'node:path'
import { pathToFileURL } from 'node:url'

import { loadPlaywright, openSession, probeBrowserClock } from './browser.mjs'
import { measuredClick, observeClassificationDraws, paintedClassification, paintedEpoch } from './business/page_timing.mjs'
import { fillLogin, limit, loginCatalogReady } from './business/pages.mjs'

process.stdin.setEncoding('utf8')
let input = ''
for await (const chunk of process.stdin) input += chunk
const fixture = JSON.parse(input)
const { accounts, apiOrigin, classificationReads: rounds, port, runId } = fixture
assert.ok(process.argv[2] && Number.isSafeInteger(rounds) && rounds > 0, 'Output path and positive classificationReads required')
assert.ok(Number.isSafeInteger(port) && port > 1023 && port <= 65535)
assert.ok(/^[a-f0-9]{32}$/.test(runId) && /^http:\/\/127\.0\.0\.1:[1-9]\d{0,4}$/.test(apiOrigin))
assert.ok(accounts.length === 2 && accounts[0].id !== accounts[1].id)
const [writer, reader] = accounts
const frontend = resolve(fixture.frontend)
const output = resolve(process.argv[2])
const origin = `http://127.0.0.1:${port}`
const comparisonFrame = '.visualization-panel .map-frame'
const identificationFrame = '.map-card .map-frame'
const identificationHistory = '/changeDetection/identification-history'
const comparisonHistory = '/changeDetection/change-history?mode=classification'
const resultPath = id => `/api/identification-results/${id}`
const button = (page, name) => page.getByRole('button', { name, exact: true })
const historyCard = (page, title) => page.locator('.result-card').filter({
  has: page.getByText(title, { exact: true }),
})
const report = {
  runId, browser: null, requestedSamplesPerSeries: rounds, basemap: 'external_tiles_blocked',
  samples: [], summaries: [], requests: [], failures: [],
}
const exportPath = `${resultPath(writer.beforeResult)}/vector`
const areaPath = `${resultPath(writer.beforeResult)}/areas`
const beforePath = `${resultPath(reader.beforeResult)}/render`
const afterPath = `${resultPath(reader.afterResult)}/render`
const comparisonList = '/api/change-results/history/unified'
const identificationList = '/api/identification-results/history'
const afterDetail = `${identificationList}/${reader.afterResult}`
const paths = new Set([exportPath, areaPath, beforePath, afterPath, comparisonList, identificationList,
  `/api/change-results/history/${reader.historyResultId}`, afterDetail])

function recordError(subject, error) {
  report.failures.push({
    subject,
    reason: error.name === 'TimeoutError' ? 'timeout' : 'operation_failed',
    location: error.stack?.match(/(?:classification_read_browser|page_timing)\.mjs:\d+/)?.[0],
    diagnostic: error.message?.match(/\bA1_DRAW_[A-Z_]+\b/)?.[0],
  })
}

async function authenticate(browser, account, otherAccount, role) {
  const { context, page } = await openSession(browser)
  const requests = []
  const captured = new Map()
  page.setDefaultTimeout(15_000)
  if (role === 'reader') await context.addInitScript(observeClassificationDraws)
  await context.route('https://*.tianditu.gov.cn/**', route => route.abort())
  await context.route(`${origin}/api/**`, async route => {
    const request = route.request()
    const url = new URL(request.url())
    if (!paths.has(url.pathname)) return route.continue()
    const id = `${runId}/${account.alias}/a5-${role}/1/${requests.length + 1}`
    const row = { id, role, method: request.method(), path: url.pathname, status: null }
    if (row.path.endsWith('/render')) {
      const query = url.searchParams
      row.parameters = {
        bbox: query.get('bbox'), srs: query.get('srs'), width: query.get('width'),
        height: query.get('height'), classes: query.getAll('classes'),
      }
    }
    requests.push(row)
    report.requests.push(row)
    captured.set(request, row)
    await route.continue({ headers: { ...request.headers(), 'x-baseline-request': id } })
  })
  page.on('response', response => {
    const row = captured.get(response.request())
    if (row !== undefined) row.status = response.status()
  })
  page.on('requestfinished', request => {
    const row = captured.get(request)
    if (row === undefined) return
    captured.delete(request)
    const timing = request.timing()
    if (timing.startTime <= 0) return
    row.startedEpochMs = timing.startTime
    if (timing.requestStart >= 0) row.sentEpochMs = timing.startTime + timing.requestStart
    if (timing.responseStart >= 0) row.firstByteEpochMs = timing.startTime + timing.responseStart
    if (timing.responseEnd >= 0) row.finishedEpochMs = timing.startTime + timing.responseEnd
  })
  page.on('requestfailed', request => {
    const row = captured.get(request)
    if (row === undefined) return
    captured.delete(request)
    row.failed = true
  })
  await page.goto(`${origin}/login`)
  await fillLogin(page, account)
  const receipt = page.waitForResponse(response => response.url() === `${origin}/api/users/login`)
  const [response] = await Promise.all([receipt, button(page, '登录').click()])
  const { data } = await response.json()
  assert.ok(response.ok() && data?.userInfo?.id === account.id, 'Wrong isolated login identity')
  await loginCatalogReady(page, origin, account, otherAccount)
  return { page, requests, token: data.token }
}

async function openDetail(page, title, expected) {
  const clicked = await measuredClick(historyCard(page, title), page)
  await page.waitForURL(url => url.searchParams.get('resultId') === String(expected))
  return clicked
}

async function measure(session, phase, round, series, previous = null) {
  const { page, requests } = session
  const cached = series === 'comparison-cached'
  const sample = { phase, round, series, account: reader.alias,
    opening: cached ? 'page_cache' : phase === 'idle' && round === 1 ? 'first' : 'reopen' }
  report.samples.push(sample)
  const start = requests.length
  let step = 'open-history'
  try {
    const comparison = series !== 'identification-after'
    const path = comparison ? beforePath : afterPath
    let detailReceipt
    if (cached) {
      assert.ok(previous?.draw, 'Comparison map was not ready for cache switch')
      await button(page, '转移主图').click()
      await paintedEpoch(page)
    } else {
      const title = comparison ? `${reader.beforeImageName} → ${reader.afterImageName}` : reader.afterImageName
      const listPath = comparison ? comparisonList : identificationList
      await page.goto(origin + (comparison ? comparisonHistory : identificationHistory), { waitUntil: 'domcontentloaded' })
      await historyCard(page, title).waitFor()
      sample.historyList = await page.evaluate(() => ({
        navigationEpochMs: performance.timeOrigin,
        readyEpochMs: performance.timeOrigin + performance.now(),
      }))
      sample.historyList.elapsedMs = sample.historyList.readyEpochMs - sample.historyList.navigationEpochMs
      sample.historyList.requestId = requests.slice(start).find(row => row.path === listPath)?.id
      if (!comparison) {
        detailReceipt = page.waitForResponse(response => new URL(response.url()).pathname === afterDetail)
        void detailReceipt.catch(() => null)
      }
      sample.clickedEpochMs = await openDetail(page, title, comparison ? reader.historyResultId : reader.afterResult)
    }
    if (comparison) {
      step = 'select-classification'
      sample.classificationTabClickedEpochMs = await measuredClick(button(page, '变化前分类'), page)
      if (cached) sample.clickedEpochMs = sample.classificationTabClickedEpochMs
    }
    step = 'wait-for-canvas'
    sample.draw = await paintedClassification(page, path, {
      mapFrame: comparison ? comparisonFrame : identificationFrame,
      drawnAfter: sample.classificationTabClickedEpochMs ?? sample.clickedEpochMs,
    })
    sample.elapsedMs = sample.draw.readyEpochMs - sample.clickedEpochMs
    if (comparison) sample.fromTabMs = sample.draw.readyEpochMs - sample.classificationTabClickedEpochMs
    step = 'verify-render-request'
    const matched = requests.slice(start).filter(row => row.path === path)
    if (cached) {
      assert.equal(matched.length, 0, 'Switch back issued another classification request')
      sample.parameters = previous.parameters
    } else {
      const [render] = matched
      assert.ok(matched.length === 1 && render.status === 200 &&
        [render.startedEpochMs, render.sentEpochMs, render.firstByteEpochMs, render.finishedEpochMs].every(Number.isFinite),
        'Classification response missing or failed')
      sample.renderRequestId = render.id
      sample.parameters = render.parameters
      sample.network = {
        elapsedMs: render.finishedEpochMs - render.startedEpochMs,
        waitForFirstByteMs: render.firstByteEpochMs - render.sentEpochMs,
        finishedToDrawMs: sample.draw.drawnEpochMs - render.finishedEpochMs,
      }
      step = 'verify-render-parameters'
      let grid = { bounds: reader.classificationBounds, crs: reader.classificationCrs }
      if (!comparison) {
        const response = await detailReceipt
        const { data } = await response.json()
        assert.ok(response.ok() && data.result_id === reader.afterResult && data.render_grid,
          'Unexpected identification history detail')
        grid = data.render_grid
      }
      sample.expectedGrid = { bounds: grid.bounds, crs: grid.crs }
      assert.deepEqual(render.parameters.bbox?.split(',').map(Number), grid.bounds)
      assert.equal(render.parameters.srs, grid.crs)
      assert.deepEqual(render.parameters.classes, ['0', '1', '2', '3', '4', '5'])
    }
    if (sample.elapsedMs > 2000) report.failures.push({ phase, round, series, reason: 'first_paint_over_2s', elapsedMs: sample.elapsedMs })
    console.log(`#68 ${phase}/${round}/${series} ${Math.round(sample.elapsedMs)} ms`)
  } catch (error) {
    sample.failed = true
    recordError(`${phase}/${round}/${series}/${step}`, error)
  }
  return sample
}

async function measurePhase(session, phase) {
  for (let round = 1; round <= rounds; round++) {
    const comparison = await measure(session, phase, round, 'comparison-before')
    await measure(session, phase, round, 'comparison-cached', comparison)
    await measure(session, phase, round, 'identification-after')
  }
}

async function queryAreas({ page, token }) {
  return page.evaluate(async ({ areaPath, token, identity }) => {
    const query = new URLSearchParams({ identity_sha256: identity })
    const response = await fetch(`${areaPath}?${query}`, {
      method: 'POST', headers: { Authorization: `Bearer ${token}` }, redirect: 'error',
      signal: AbortSignal.timeout(300_000),
    })
    const { data, message } = await response.json()
    return { status: response.status, resultId: data?.result_id, areaStatus: data?.area_status,
      scanned: message === '面积统计完成' }
  }, { areaPath, token, identity: writer.beforeIdentity })
}

const p95 = values => values.toSorted((left, right) => left - right)[Math.ceil(0.95 * values.length) - 1]
const overlap = (...windows) => Math.max(0, Math.min(...windows.map(window => window.end))
  - Math.max(...windows.map(window => window.start)))

async function verifyOverlap() {
  const log = await readFile(resolve(dirname(output), 'server.jsonl'), 'utf8')
  const rows = log.slice(0, log.lastIndexOf('\n')).split(/\r?\n/)
    .map(line => JSON.parse(line)).filter(row => row.runId === runId)
  const requestIds = new Set(report.requests.map(row => row.id))
  for (const row of rows) {
    if (row.event === 'classification_lock_acquire' && row.outcome === 'timeout' && requestIds.has(row.requestId)) {
      report.failures.push({ reason: 'classification_lock_timeout', requestId: row.requestId })
    }
  }
  function stage(requestId, name) {
    const start = rows.find(row => row.requestId === requestId && row.event === `${name}_started`)
    const end = rows.find(row => row.requestId === requestId && row.event === `${name}_finished` && row.succeeded)
    return start && end ? { start: start.serverEpochMs, end: end.serverEpochMs } : null
  }
  const vector = stage(report.requests.find(row => row.role === 'export' && row.path === exportPath)?.id, 'identification_vector')
  const area = stage(report.requests.find(row => row.role === 'areas' && row.path === areaPath)?.id, 'classification_area_scan')
  report.serverWork = { vector, area, vectorAndAreaMs: vector && area ? overlap(vector, area) : 0 }
  const firstList = report.samples.find(sample => sample.phase === 'interference')?.historyList
  const firstRequest = report.requests.find(row => row.id === firstList?.requestId)
  report.firstReaderRequest = null
  if (firstRequest?.firstByteEpochMs !== undefined && firstRequest.sentEpochMs !== undefined) {
    const waitForFirstByteMs = firstRequest.firstByteEpochMs - firstRequest.sentEpochMs
    report.firstReaderRequest = {
      requestId: firstRequest.id,
      status: firstRequest.status,
      sentAfterExportClickMs: firstRequest.sentEpochMs - report.exportClickedEpochMs,
      waitForFirstByteMs,
      firstByteWithin2s: waitForFirstByteMs <= 2000,
      listReadyMs: firstList.elapsedMs,
      idleListReadyMs: report.samples.find(sample => sample.phase === 'idle')?.historyList?.elapsedMs,
      firstByteBeforeExportFinished: vector ? firstRequest.firstByteEpochMs + report.clock.offsetMs < vector.end : null,
    }
  }
  if (!(report.serverWork.vectorAndAreaMs > 0)) report.failures.push({ reason: 'vector_and_area_did_not_overlap' })
  for (const sample of report.samples.filter(sample => sample.phase === 'interference' && sample.draw && !sample.failed)) {
    const offset = report.clock.offsetMs
    const showing = { start: sample.clickedEpochMs + offset, end: sample.draw.readyEpochMs + offset }
    const render = sample.renderRequestId === undefined ? null : stage(sample.renderRequestId, 'classification_render')
    sample.overlap = {
      openedWhileVectorBusyMs: vector ? overlap(vector, showing) : 0,
      renderWhileVectorBusyMs: vector && render ? overlap(vector, render) : null,
      vectorAreaAndRenderMs: vector && area && render ? overlap(vector, area, render) : null,
    }
    if (!(sample.overlap.openedWhileVectorBusyMs > 0) ||
        (sample.renderRequestId !== undefined && !(sample.overlap.renderWhileVectorBusyMs > 0))) {
      report.failures.push({ phase: sample.phase, round: sample.round, series: sample.series, reason: 'classification_and_vector_did_not_overlap' })
    }
  }
}

function summarize() {
  for (const series of ['comparison-before', 'comparison-cached', 'identification-after']) {
    const valid = phase => report.samples.filter(sample => sample.series === series && sample.phase === phase && !sample.failed)
    const idle = valid('idle')
    const interference = valid('interference')
    if (idle.length !== rounds || interference.length !== rounds) {
      report.failures.push({ series, reason: 'missing_samples', idle: idle.length, interference: interference.length })
      continue
    }
    const parameters = JSON.stringify(idle[0].parameters)
    if (idle.concat(interference).some(sample => JSON.stringify(sample.parameters) !== parameters)) {
      report.failures.push({ series, reason: 'render_parameters_changed' })
    }
    const idleP95Ms = p95(idle.map(sample => sample.elapsedMs))
    const interferenceP95Ms = p95(interference.map(sample => sample.elapsedMs))
    const increaseMs = interferenceP95Ms - idleP95Ms
    report.summaries.push({ series, idleCount: idle.length, interferenceCount: interference.length,
      idleP95Ms, interferenceP95Ms, increaseMs })
    if (increaseMs > 200) report.failures.push({ series, reason: 'p95_increase_over_200ms', increaseMs })
  }
}

let stage = 'setup'
let previewServer
let browser
try {
  const isolated = await fetch(`${apiOrigin}/api/__a1/clock`, { redirect: 'error', signal: AbortSignal.timeout(5000) })
  assert.ok(isolated.ok && (await isolated.json()).runId === runId, 'Wrong isolated backend')
  assert.ok((await stat(resolve(frontend, 'dist/index.html'))).isFile(), 'Build frontend dist first')
  const require = createRequire(resolve(frontend, 'package.json'))
  const { preview } = await import(pathToFileURL(require.resolve('vite')).href)
  previewServer = await preview({
    configFile: false, root: frontend, logLevel: 'error',
    preview: { host: '127.0.0.1', port, strictPort: true, proxy: { '/api': apiOrigin } },
  })
  const { chromium } = await loadPlaywright(frontend)
  browser = await chromium.launch({ channel: 'chrome', headless: true })
  report.browser = browser.version()
  stage = 'authenticate'
  const downloadSession = await authenticate(browser, writer, reader, 'export')
  const areasSession = await authenticate(browser, writer, reader, 'areas')
  const viewSession = await authenticate(browser, reader, writer, 'reader')
  const { best } = await probeBrowserClock(viewSession.page, runId)
  assert.ok(best !== null, 'No valid browser/server clock sample')
  report.clock = best
  await downloadSession.page.goto(origin + identificationHistory)
  const writerPreview = downloadSession.page.waitForResponse(response => {
    const url = new URL(response.url())
    return url.origin === origin && url.pathname === `${resultPath(writer.beforeResult)}/render`
  })
  const [writerImage] = await Promise.all([writerPreview,
    openDetail(downloadSession.page, writer.beforeImageName, writer.beforeResult)])
  assert.ok(writerImage.ok() && await writerImage.finished() === null, 'Export history map did not load')
  await downloadSession.page.getByLabel('矢量格式').selectOption('gpkg')
  stage = 'idle'
  await measurePhase(viewSession, 'idle')

  stage = 'interference'
  const { page } = downloadSession
  const download = page.waitForEvent('download', { timeout: 30 * 60_000 })
  void download.catch(() => null)
  const started = page.waitForRequest(request => {
    const url = new URL(request.url())
    return url.origin === origin && url.pathname === exportPath && url.searchParams.get('format') === 'gpkg'
  })
  const [exportRequest, clicked] = await Promise.all([started, measuredClick(button(page, '导出矢量'), page)])
  report.exportClickedEpochMs = clicked
  const [areaCheck, exportCheck, readerCheck] = await Promise.allSettled([
    queryAreas(areasSession),
    (async () => {
      const response = await exportRequest.response()
      assert.ok(response?.ok(), 'GeoPackage request failed')
      assert.equal(await response.finished(), null)
      const file = await limit(download, 15_000)
      assert.ok(file?.suggestedFilename().endsWith('.gpkg') && await file.failure() === null, 'GeoPackage download failed')
    })(),
    measurePhase(viewSession, 'interference'),
  ])
  if (areaCheck.status === 'fulfilled') {
    report.area = areaCheck.value
    if (report.area.status !== 200 || report.area.resultId !== writer.beforeResult ||
        report.area.areaStatus !== 'SUCCEEDED' || !report.area.scanned) report.failures.push({ reason: 'area_scan_failed_or_reused' })
  } else recordError('area-scan', areaCheck.reason)
  if (exportCheck.status === 'rejected') recordError('gpkg-export', exportCheck.reason)
  if (readerCheck.status === 'rejected') recordError('interference-reader', readerCheck.reason)
  stage = 'verify_overlap'
  await verifyOverlap()
} catch (error) {
  recordError(stage, error)
} finally {
  summarize()
  report.passed = report.failures.length === 0
  try {
    await writeFile(output, JSON.stringify(report, null, 2) + '\n', { flag: 'wx' })
  } finally {
    await browser?.close()
    await previewServer?.close()
  }
}
if (!report.passed) process.exitCode = 1
