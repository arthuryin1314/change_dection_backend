import assert from 'node:assert/strict'
import { open, writeFile } from 'node:fs/promises'
import { createRequire } from 'node:module'
import { join, resolve } from 'node:path'
import { performance } from 'node:perf_hooks'
import { pathToFileURL } from 'node:url'
import { estimateClock, loadPlaywright, openSession } from './browser.mjs'
import { measuredClick, observeClassificationDraws, paintedClassification, paintedEpoch } from './business/page_timing.mjs'
import { startResourceSampler, summarizeResources } from './measurement_resources.mjs'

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
const reportTimeout = 125_000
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
  await page.goto(`${origin}/login`)
  await page.getByPlaceholder('请输入手机号', { exact: true }).fill(account.phone)
  await page.getByPlaceholder('请输入密码', { exact: true }).fill(account.password)
  await button(page, '登录').click()
  const response = await receipt
  assert.equal(response.status(), 200)
  const { data } = await response.json()
  assert.equal(data.userInfo.id, account.id)
  const token = data.token
  await page.waitForURL(`${origin}/database`)
  await page.getByRole('cell', { name: account.ownerImageName, exact: true }).waitFor()
  const exchanges = await page.evaluate(async runId => {
    const now = () => performance.timeOrigin + performance.now()
    const samples = []
    for (let round = 0; round < 5; round++) {
      const browserSentEpochMs = now()
      const response = await fetch('/api/__a1/clock', { cache: 'no-store', redirect: 'error' })
      const browserReceivedEpochMs = now()
      const data = await response.json()
      if (!response.ok || data.runId !== runId) throw new Error('Wrong isolated backend')
      samples.push({ browserSentEpochMs, browserReceivedEpochMs, ...data })
    }
    return samples
  }, fixture.runId)
  const clock = estimateClock(exchanges)
  assert.ok(clock.best !== null)
  report.clocks[`${account.alias}-${sessionNumber}`] = clock
  session.probeProgress = () => page.evaluate(async ({ request, token }) => {
    const result = await fetch(`/api/change-results/${request}`, {
      cache: 'no-store', headers: { Authorization: `Bearer ${token}` },
    })
    const { data } = await result.json()
    return { httpStatus: result.status, phase: data?.phase, status: data?.status, requestId: data?.request_id }
  }, { request: account.historyRequestId, token })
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
    const statuses = session.page.locator('[role=status]:visible, [role=alert]:visible')
    sample.lastVisibleStates = (await statuses.allTextContents()).map(value => value.trim()).filter(Boolean)
    sample.errorLocation = error.stack?.match(/imagery_browser\.mjs:\d+:\d+/)?.[0]
    await session.page.screenshot({ path: join(output, `${session.account.alias}-${business}.png`) })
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
  await session.page.goto(`${origin}${history}?mode=${mode}`)
  await historyRow(session).click()
}

async function userQueries(session, sample) {
  const { page, account } = session
  await page.goto(`${origin}${history}?mode=classification`)
  await historyRow(session).waitFor()
  sample.historyReadyEpochMs = await paintedEpoch(page)
  sample.progress = await session.probeProgress()
  assert.equal(sample.progress.requestId, account.historyRequestId)
  assert.equal(sample.progress.httpStatus, 200)
  assert.equal(sample.progress.status, 'SUCCEEDED')
}

async function pdf(session, sample, path, { closeAndReopen = false, reader } = {}) {
  const { page } = session
  const dialog = page.getByRole('dialog', { name: 'PDF 报告预览' })
  const choose = button(page, '预览 PDF 报告')
  const exportButton = button(dialog, '导出 PDF')
  const errorNotice = dialog.getByRole('alert')
  async function checkError() {
    if (await errorNotice.isVisible()) {
      sample.errorFeedback = { message: await errorNotice.innerText(), visibleEpochMs: await paintedEpoch(page) }
      throw new Error('ReportGenerationFailed')
    }
  }
  const firstRequest = closeAndReopen ? page.waitForRequest(value => new URL(value.url()).pathname === path) : null
  sample.clickedEpochMs = await measuredClick(choose, page)
  let queries
  if (closeAndReopen) {
    await firstRequest
    const waiting = dialog.getByText('正在生成 PDF 报告，请稍候…', { exact: true })
    await waiting.or(exportButton).or(errorNotice).first().waitFor()
    await checkError()
    if (await waiting.isVisible()) sample.waitingVisibleEpochMs = await paintedEpoch(page)
    queries = attempt(reader, 'history-progress-during-pdf', details => userQueries(reader, details))
    sample.closedEpochMs = await measuredClick(button(dialog, '关闭'), page)
    await dialog.waitFor({ state: 'hidden' })
    sample.reopenedEpochMs = await measuredClick(choose, page)
  }
  try {
    await exportButton.or(errorNotice).first().waitFor({ timeout: reportTimeout })
    await checkError()
    const iframe = dialog.locator('iframe[title="PDF 报告预览"][src^="blob:"]')
    await iframe.waitFor()
    sample.previewAndDownloadEpochMs = await paintedEpoch(page)
    const target = join(output, `${sample.business}.pdf`)
    await downloadFile(page, exportButton, target, Buffer.from('%PDF-'), sample, { clickField: 'exportClickedEpochMs' })
    await button(dialog, '关闭').click()
  } finally {
    if (queries !== undefined) sample.readerOutcome = (await queries).failure ?? 'success'
  }
  if (closeAndReopen) assert.equal(sample.readerOutcome, 'success')
}

async function artifactDownload(session, sample, kind) {
  const { page } = session
  const isZip = kind === 'zip'
  const trigger = button(page, isZip ? '下载全部 ZIP' : '导出矢量')
  const prefix = isZip ? Buffer.from([0x50, 0x4b, 3, 4]) : Buffer.from('SQLite format 3\0')
  const target = join(output, `${sample.business}.${isZip ? 'zip' : 'gpkg'}`)
  await downloadFile(page, trigger, target, prefix, sample, { timeout: isZip ? 65_000 : 1_805_000 })
}

async function existingMap(session, sample) {
  const { page, account } = session
  const route = `/api/identification-results/${account.classificationResultId}/render`
  await page.goto(`${origin}${history}?mode=classification`)
  sample.clickedEpochMs = await measuredClick(historyRow(session), page)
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
  await page.goto(`${origin}/changeDetection/change`)
  await page.locator('.model-control .el-select').click()
  await page.getByRole('option').filter({ hasText: account.modelLabel }).click()
  for (const [period, name] of [['变化前', account.beforeImageName], ['变化后', account.afterImageName]]) {
    const panel = page.locator('.period-panel').filter({ has: page.getByText(period, { exact: true }) })
    await panel.getByRole('cell', { name, exact: true }).click()
  }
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
  const unit = page.getByRole('combobox', { name: '显示单位' })
  await unit.click({ trial: true })
  sample.matrixReadyEpochMs = await paintedEpoch(page)
  const visualResponse = await visualization
  assert.equal(new URL(visualResponse.url()).pathname, `${changePath}/${sample.requestId}/artifacts/visualization.png`)
  assert.equal(visualResponse.status(), 200)
  await visualResponse.finished()
  sample.transitionPngEpochMs = now()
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
  const [writer, reader] = await Promise.all(fixture.accounts.map(account => login(browser, account)))
  assert.notEqual(writer.account.id, reader.account.id)
  await attempt(reader, 'history-progress-idle', sample => userQueries(reader, sample))
  await attempt(writer, 'classification-pdf-new', async sample => {
    await openHistory(writer, 'classification')
    await pdf(writer, sample, `${changePath}/history/${writer.account.historyResultId}/report.pdf`)
  })
  await attempt(writer, 'classification-pdf-close-reopen', async sample => {
    await openHistory(writer, 'classification')
    await pdf(writer, sample, `${changePath}/history/${writer.account.historyResultId}/report.pdf`,
      { closeAndReopen: true, reader })
  })
  if (writer.account.binaryTaskId) await attempt(writer, 'binary-pdf-new', async sample => {
    await openHistory(writer, 'binary')
    await pdf(writer, sample, `/api/binary-change-tasks/${writer.account.binaryTaskId}/result/report.pdf`)
  })
  if (fixture.maps) {
    await attempt(reader, 'existing-map-idle', sample => existingMap(reader, sample))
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
} catch (error) {
  report.setupFailure = { type: error.name, location: error.stack?.match(/imagery_browser\.mjs:\d+:\d+/)?.[0] }
} finally {
  await browser?.close()
  await frontendServer?.close()
  await Promise.all(Object.values(samplers).map(sampler => sampler.stop()))
  report.resources = Object.fromEntries(Object.entries(samplers).map(([role, sampler]) => [role, summarizeResources(sampler.samples)]))
  await writeFile(join(output, 'browser.json'), `${JSON.stringify(report, null, 2)}\n`, { flag: 'wx' })
}
process.exitCode = report.setupFailure || report.attempts.some(sample => sample.failure) ? 1 : 0
