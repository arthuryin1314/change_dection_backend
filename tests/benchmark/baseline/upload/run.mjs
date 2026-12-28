import assert from 'node:assert/strict'
import { fork } from 'node:child_process'
import { createHash } from 'node:crypto'
import { once } from 'node:events'
import { createReadStream } from 'node:fs'
import { readFile, stat, writeFile } from 'node:fs/promises'
import { basename, dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import { parseArgs } from 'node:util'
import { estimateClock, loadPlaywright, openSession } from '../../browser.mjs'
import { measuredClick, paintedEpoch } from '../../business/page_timing.mjs'
import { fillLogin, loginCatalogReady } from '../../business/pages.mjs'
import { calibrationCriteria } from '../../calibration/criteria.mjs'
import { startResourceSampler, summarizeResources } from '../../measurement_resources.mjs'
import { describeFingerprintCpu, watchBrowserCpu, watchUploadProgress } from './attribution.mjs'
import { observeWmsDraws, paintedImage } from './map.mjs'
import { businessChunkConcurrency, directPath, summarizeTransfers } from './report.mjs'

const { values } = parseArgs({ options: {
  fixture: { type: 'string' }, output: { type: 'string' }, tif: { type: 'string' }, sha256: { type: 'string' },
  'boundary-base': { type: 'string' }, date: { type: 'string' }, resolution: { type: 'string' },
  frontend: { type: 'string', default: resolve(import.meta.dirname, '../../../../../change_detection') },
  port: { type: 'string', default: '5260' }, python: { type: 'string', default: 'python' },
  'direct-first': { type: 'boolean', default: false },
} })
assert.ok(values.fixture && values.output && values.tif, 'Provide --fixture, --output and --tif')
assert.match(values.sha256 ?? '', /^[a-f0-9]{64}$/)
assert.match(values.date ?? '', /^\d{4}-\d{2}-\d{2}$/)
assert.ok(Number(values.resolution) > 0 && Number.isFinite(Number(values.resolution)))
assert.ok(Number.isSafeInteger(Number(values.port)) && Number(values.port) > 1023 && Number(values.port) <= 65_535)

const image = resolve(values.tif)
const imageStat = await stat(image)
const bytes = imageStat.size
assert.ok(imageStat.isFile() && bytes > 0 && /\.tiff?$/i.test(image))
// Frozen frontend revisions used by the historical baseline still need these files.
const boundary = values['boundary-base']
  ? ['.shp', '.dbf', '.prj'].map(extension => resolve(`${values['boundary-base']}${extension}`))
  : []
const boundaryStats = await Promise.all(boundary.map(path => stat(path)))
assert.ok(boundaryStats.every(item => item.isFile() && item.size > 0))
const overview = await stat(`${image}.ovr`).catch(error => {
  if (error.code !== 'ENOENT') throw error
  return null
})
const directory = dirname(resolve(values.fixture))
const fixture = JSON.parse(await readFile(values.fixture, 'utf8'))
const state = JSON.parse(await readFile(resolve(directory, 'state.json'), 'utf8'))
const geoServer = 'http://127.0.0.1:18599/geoserver'
const geoOrigin = new URL(geoServer).origin
const [account] = fixture.accounts
assert.ok(/^http:\/\/127\.0\.0\.1:[1-9]\d{0,4}$/.test(fixture.apiOrigin))
assert.match(fixture.runId, /^[a-f0-9]{32}$/)
assert.ok(state.runId === fixture.runId && /^assets-[a-z0-9_]+$/i.test(state.scratch) && Number.isSafeInteger(state.pid))
assert.ok(fixture.uploadBytes === bytes && fixture.geoServer === geoServer && fixture.detailedTiming === true &&
  fixture.workerActive === false && fixture.accounts.length === 1 && account.alias === 'u001')
const confirmed = await fetch(`${fixture.apiOrigin}/api/__a1/clock`, { redirect: 'error', signal: AbortSignal.timeout(5_000) })
assert.ok(confirmed.ok && (await confirmed.json()).runId === fixture.runId, 'A1 isolated database confirmation failed')

const frontend = resolve(values.frontend)
const origin = `http://127.0.0.1:${values.port}`
const { chromium } = await loadPlaywright(frontend)
const imageName = `A2-${basename(image)}`
const order = values['direct-first'] ? ['direct', 'business'] : ['business', 'direct']
const result = { runId: fixture.runId, input: { image: basename(image), bytes, sha256: values.sha256,
  adjacentOverviewBytes: overview?.size ?? null,
  boundary: boundary.map((path, index) => ({ name: basename(path), bytes: boundaryStats[index].size })),
  imageName, captureDate: values.date, resolution: Number(values.resolution) }, order,
  cache: 'one_sequential_source_verification_pass_before_each_transfer', storage: 'same_isolated_upload_volume',
  basemap: 'external_tiles_blocked', network: 'same_browser_and_vite_proxy_over_loopback',
  concurrentUsers: 1, businessChunkConcurrency,
  business: { requests: [] }, direct: { requests: [] }, warnings: [], resources: {} }
const button = (page, label) => page.getByRole('button', { name: label, exact: true })
const measuredBusiness = '/api/images'
const receiptTimeout = 900_000
const traceHeader = 'x-baseline-request'
let server
let browser
let browserCdp

async function digests(path, algorithms) {
  const hashes = algorithms.map(name => createHash(name))
  for await (const chunk of createReadStream(path, { highWaterMark: 1024 * 1024 })) {
    for (const hash of hashes) hash.update(chunk)
  }
  return hashes.map(hash => hash.digest('hex'))
}

async function clock(page) {
  const exchanges = await page.evaluate(async () => {
    const now = () => performance.timeOrigin + performance.now()
    const rows = []
    for (let index = 0; index < 5; index++) {
      const browserSentEpochMs = now()
      const response = await fetch('/api/__a1/clock', { cache: 'no-store', redirect: 'error' })
      const browserReceivedEpochMs = now()
      if (!response.ok) throw new Error('A2 isolation clock unavailable')
      rows.push({ browserSentEpochMs, browserReceivedEpochMs, ...await response.json() })
    }
    return rows
  })
  assert.ok(exchanges.every(row => row.runId === fixture.runId && row.detailedTiming === true))
  return estimateClock(exchanges)
}

function isResponse(response, path, method) {
  return response.request().method() === method && new URL(response.url()).pathname === path
}

function isUploadRequest(method, path) {
  return (method === 'POST' && (path === measuredBusiness || path === `${measuredBusiness}/uploads`)) ||
    (method === 'PUT' && path.startsWith(`${measuredBusiness}/uploads/`))
}

function observeUploadRequests(page, samples, onInitialize) {
  const requests = new Map()
  const start = request => {
    const path = new URL(request.url()).pathname
    const method = request.method()
    if (!isUploadRequest(method, path)) return
    const row = { id: null, path, method, status: null, sentEpochMs: null, finishedEpochMs: null, failure: null }
    requests.set(request, row)
    samples.push(row)
    if (method === 'POST' && path === `${measuredBusiness}/uploads`) onInitialize(request)
  }
  const receive = response => {
    const row = requests.get(response.request())
    if (!row) return
    row.id = response.headers()[traceHeader] ?? null
    row.status = response.status()
  }
  const finish = request => {
    const row = requests.get(request)
    if (!row) return
    const timing = request.timing()
    if (timing.startTime > 0 && timing.requestStart >= 0) row.sentEpochMs = timing.startTime + timing.requestStart
    if (timing.startTime > 0 && timing.responseEnd >= 0) row.finishedEpochMs = timing.startTime + timing.responseEnd
    row.failure = request.failure()?.errorText ?? null
  }
  page.on('request', start)
  page.on('response', receive)
  page.on('requestfinished', finish)
  page.on('requestfailed', finish)
  return () => {
    page.off('request', start)
    page.off('response', receive)
    page.off('requestfinished', finish)
    page.off('requestfailed', finish)
  }
}

async function prepareNewImage(page) {
  await button(page, '上传影像').click()
  const dialog = page.getByRole('dialog', { name: '上传影像' })
  for (const [label, value] of [['影像名称', imageName], ['影像分辨率', values.resolution],
    ['卫星名称', 'A2 隔离样例'], ['影像类型', 'RGB'], ['区域代码', '320612']]) {
    await dialog.locator('.el-form-item').filter({ hasText: label }).locator('input').fill(value)
  }
  const date = dialog.getByPlaceholder('请选择日期', { exact: true })
  await date.fill(values.date)
  await date.press('Tab')
  await dialog.locator('input[type=file][accept=".tif,.tiff"]').setInputFiles(image)
  if (boundary.length > 0) {
    await dialog.locator('input[type=file][accept=".shp,.prj,.dbf"]').setInputFiles(boundary)
  }
  return button(dialog, '确认')
}

async function identify(context, row) {
  const page = await context.newPage()
  let stage = 'identification_page'
  try {
    await page.goto(`${origin}/changeDetection/identification`)
    const selects = page.locator('.control-panel .select-list .el-select')
    stage = 'image_selection'
    await selects.nth(0).click()
    await page.getByRole('option', { name: imageName, exact: true }).click()
    stage = 'model_selection'
    await selects.nth(1).click()
    await page.getByRole('option').filter({ hasText: account.modelLabel }).click()
    stage = 'identification_acceptance'
    const [response] = await Promise.all([
      page.waitForResponse(item => isResponse(item, '/api/identification-results', 'POST')),
      button(page, '地物识别').click(),
    ])
    const data = await response.json()
    const submitted = response.request().postDataJSON()
    const timing = response.request().timing()
    const readyEpochMs = timing.responseEnd >= 0 ? timing.startTime + timing.responseEnd : await paintedEpoch(page)
    assert.ok(response.status() === 202 && submitted.image_id === row.id && /^[a-f0-9]{32}$/.test(data.data.result_id),
      'New identification was not accepted for the uploaded image')
    return { status: response.status(), resultId: data.data.result_id, readyEpochMs }
  } catch (error) {
    return { failure: error.name, stage, feedback: error.message.split('\n')[0] }
  } finally {
    await page.close()
  }
}

async function previewImage(page, row) {
  assert.ok(row.layer_name && Array.isArray(row.bbox) && row.bbox.length === 4)
  const layer = `a2_${fixture.runId}:${row.layer_name}`
  const entry = page.getByRole('row').filter({ has: page.getByRole('cell', { name: imageName, exact: true }) })
  const clickedEpochMs = await measuredClick(button(entry, '影像预览'), page)
  try {
    return { clickedEpochMs, ...await paintedImage(page, origin, layer, row.bbox) }
  } catch (error) {
    const frames = await page.locator('.preview-map-wrap .ol-viewport canvas').evaluateAll(canvases =>
      canvases.map(canvas => ({ width: canvas.width, height: canvas.height, drawnTiles: window.a2WmsDraws?.get(canvas)?.size ?? 0 })))
    return { failure: error.name, clickedEpochMs, stage: 'map_paint', frames }
  }
}

async function businessUpload(context, page, captureCpu) {
  const sample = result.business
  const confirm = await prepareNewImage(page)
  let initializeCpu
  sample.progress = null
  const stopProgress = await watchUploadProgress(confirm, sample.cpuCaptureErrors)
  const stopCapture = observeUploadRequests(page, sample.requests, request => {
    if (initializeCpu !== undefined) return
    initializeCpu = captureCpu('upload_initialize')
    try {
      const payload = request.postDataJSON()
      if (payload !== null) sample.uploadInitialization = { fileName: payload.fileName, bytes: payload.fileSize, md5: payload.fileHash }
    } catch (error) {
      sample.cpuCaptureErrors.push({ stage: 'upload_initialize_body', failure: error.name })
    }
  })
  await captureCpu('before_click')
  const notice = page.locator('.el-message--error, .el-message--warning').first()
  const [outcome] = await Promise.all([
    Promise.race([
      page.waitForResponse(item => isResponse(item, measuredBusiness, 'POST'), { timeout: receiptTimeout })
        .then(async receipt => { await receipt.finished(); return { receipt } }),
      notice.waitFor({ timeout: receiptTimeout }).then(() => notice.innerText()).then(feedback => ({ feedback })),
    ]),
    measuredClick(confirm, page).then(clicked => { sample.clickedEpochMs = clicked }),
  ]).finally(async () => {
    stopCapture()
    if (stopProgress !== null) {
      try { sample.progress = await stopProgress() } catch (error) {
        sample.cpuCaptureErrors.push({ stage: 'upload_progress', failure: error.name })
      }
    }
    await initializeCpu
    await captureCpu('upload_receipt')
  })
  if (!outcome.receipt) {
    sample.feedback = outcome.feedback
    sample.failure = 'upload_failed_before_image_receipt'
    return
  }
  const { receipt } = outcome
  sample.status = receipt.status()
  const body = await receipt.json()
  if (!receipt.ok()) {
    sample.feedback = typeof body.detail === 'string' ? body.detail : await page.getByRole('alert').allTextContents()
    sample.failure = 'image_create_failed'
    return
  }
  const row = body.data
  assert.ok(Number.isSafeInteger(row.id) && row.image_name === imageName, 'Unexpected image in upload receipt')
  sample.imageId = row.id
  const endpoints = Object.entries({ map: previewImage(page, row), identification: identify(context, row) })
  const observed = await Promise.allSettled(endpoints.map(([, observation]) => observation))
  for (const [index, settled] of observed.entries()) {
    const [endpoint] = endpoints[index]
    if (settled.status === 'fulfilled') sample[endpoint] = settled.value
    else sample[endpoint] = { failure: settled.reason.name }
  }
}

async function directUpload(page, captureCpu) {
  const sample = result.direct
  const directId = `${fixture.runId}/${account.alias}/direct/1/1`
  await page.evaluate(({ directId, directPath }) => {
    const picker = document.createElement('input')
    picker.id = 'a2-direct-file'
    picker.type = 'file'
    const submit = document.createElement('button')
    submit.id = 'a2-direct-send'
    submit.textContent = 'A2 直传原图'
    submit.addEventListener('click', () => {
      window.a2Direct = fetch(directPath, { method: 'POST', body: picker.files[0],
        headers: { 'x-baseline-request': directId }, redirect: 'error' })
        .then(async response => ({ status: response.status, ...await response.json() }))
        .catch(error => ({ failure: error.name }))
    }, { once: true })
    const control = document.createElement('div')
    Object.assign(control.style, { position: 'fixed', top: '5px', left: '5px', zIndex: '2147483647', background: 'white' })
    control.append(picker, submit)
    document.body.append(control)
  }, { directId, directPath })
  await page.locator('#a2-direct-file').setInputFiles(image)
  sample.requestId = directId
  await captureCpu('before_click')
  sample.clickedEpochMs = await measuredClick(page.locator('#a2-direct-send'), page)
  await page.waitForFunction(async () => Boolean(await window.a2Direct), null, { timeout: receiptTimeout })
  sample.receipt = await page.evaluate(() => window.a2Direct)
  await captureCpu('direct_receipt')
}

async function collect(mode) {
  const sample = result[mode]
  sample.cpuSnapshots = []
  sample.cpuCaptureErrors = []
  const samplers = { driver: startResourceSampler(values.python, process.pid, server.pid),
    server: startResourceSampler(values.python, state.pid, process.pid),
    frontendProxy: startResourceSampler(values.python, server.pid, process.pid) }
  let context
  let stage = 'resource_sampling'
  try {
    await Promise.all(Object.values(samplers).map(sampler => sampler.ready))
    stage = 'browser_login'
    const session = await openSession(browser)
    context = session.context
    const { page } = session
    page.setDefaultTimeout(15_000)
    await context.addInitScript(observeWmsDraws)
    await page.goto(`${origin}/login`)
    await fillLogin(page, account)
    await button(page, '登录').click()
    await loginCatalogReady(page, origin, account)
    stage = 'clock_before'
    sample.clockBefore = await clock(page)
    const captureCpu = await watchBrowserCpu(browserCdp, page, sample).catch(error => {
      sample.cpuCaptureErrors.push({ stage: 'enable', failure: error.name })
      return async () => {}
    })
    stage = mode === 'business' ? 'business_upload' : 'direct_transfer'
    if (mode === 'business') await businessUpload(context, page, captureCpu)
    else await directUpload(page, captureCpu)
    stage = 'clock_after'
    sample.clockAfter = await clock(page)
  } catch (error) {
    sample.failure = error.name
    sample.failureStage = stage
    sample.feedback = error.message.split('\n')[0]
  } finally {
    await context?.close()
    await Promise.all(Object.values(samplers).map(sampler => sampler.stop()))
    result.resources[mode] = Object.fromEntries(Object.entries(samplers).map(([role, sampler]) =>
      [role, summarizeResources(sampler.samples)]))
  }
  const { clockBefore, clockAfter } = sample
  if ([clockBefore, clockAfter].every(item => item?.best && item.best.uncertaintyMs <= calibrationCriteria.maxClockUncertaintyMs) &&
      Math.abs(clockBefore.best.offsetMs - clockAfter.best.offsetMs) <= calibrationCriteria.maxServerClockDriftMs) {
    sample.clockOffsetMs = clockBefore.best.offsetMs
  } else result.warnings.push({ mode, reason: 'clock_uncertainty_or_drift' })
}

try {
  await writeFile(resolve(directory, 'upload-started'), `${new Date().toISOString()}\n`, { flag: 'wx' })
  server = fork(fileURLToPath(new URL('./preview.mjs', import.meta.url)),
    [frontend, values.port, fixture.apiOrigin, geoOrigin, fixture.runId, account.alias], { windowsHide: true })
  const [startup] = await Promise.race([once(server, 'message'), once(server, 'exit')])
  assert.equal(startup, 'ready', 'Isolated Vite preview did not start')
  browser = await chromium.launch({ channel: 'chrome', headless: true,
    args: ['--no-proxy-server', '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1, EXCLUDE localhost'] })
  result.browser = browser.version()
  browserCdp = await browser.newBrowserCDPSession()
  result.processRoles = { driver: process.pid, preview: server.pid, server: state.pid }
  for (const mode of order) {
    const [sourceSha256, sourceMd5] = await digests(image, ['sha256', 'md5'])
    assert.equal(sourceSha256, values.sha256, 'Source TIFF no longer matches its expected SHA-256')
    if (mode === 'business') result.input.md5 = sourceMd5
    await collect(mode)
  }
  if (result.direct.receipt?.status === 200) {
    const stored = resolve(directory, state.scratch, 'uploads/a2-direct.tif')
    const [storedSha256] = await digests(stored, ['sha256'])
    result.direct.storedSha256 = storedSha256
  }
  const journal = await readFile(resolve(directory, 'server.jsonl'), 'utf8')
  const events = journal.split(/\r?\n/).filter(Boolean).map(line => JSON.parse(line)).filter(row => row.runId === fixture.runId)
  result.transfers = summarizeTransfers({ bytes, sha256: values.sha256, chunkCount: Math.ceil(bytes / (10 * 1024 * 1024)),
    business: result.business, direct: result.direct, events })
  const initialize = result.business.requests.find(row => row.method === 'POST' && row.path === `${measuredBusiness}/uploads`)
  result.cpuAttribution = Object.fromEntries(order.map(mode => [mode, describeFingerprintCpu({
    mode,
    clickedEpochMs: result[mode].clickedEpochMs,
    startEpochMs: result[mode].progress?.hashingVisibleEpochMs,
    initializedEpochMs: mode === 'business' ? initialize?.sentEpochMs : null,
    expectedMd5: mode === 'business' ? result.input.md5 : null,
    submittedMd5: result[mode].uploadInitialization?.md5,
    roles: result.processRoles, snapshots: result[mode].cpuSnapshots, samples: result.resources[mode].driver.samples,
  })]))
  const { allDataReceivedOffsetMs } = result.transfers.business
  if (Number.isFinite(allDataReceivedOffsetMs)) {
    const received = result.business.clickedEpochMs + allDataReceivedOffsetMs
    for (const endpoint of ['map', 'identification']) {
      const ready = result.business[endpoint]?.readyEpochMs
      if (Number.isFinite(ready) && ready >= received) {
        result.transfers.business[`${endpoint}AfterReceiveMs`] = ready - received
        result.transfers.business[`${endpoint}AfterClickMs`] = ready - result.business.clickedEpochMs
      }
    }
  }
  for (const [mode, resources] of Object.entries(result.resources)) {
    if (!resources.driver.complete || resources.driver.saturated || !resources.server.complete || !resources.frontendProxy.complete) {
      result.warnings.push({ mode, reason: 'resource_samples_missing_or_driver_saturation' })
    }
  }
} catch (error) {
  result.error = { name: error.name, detail: error.message.split('\n')[0] }
} finally {
  await browser?.close()
  if (server?.connected) {
    const stopped = once(server, 'exit')
    server.disconnect()
    await stopped
  }
  result.status = result.error || result.warnings.length > 0 || result.transfers?.businessToDirectPercent == null ||
    !Number.isFinite(result.transfers.business.firstChunkSentOffsetMs) || !Number.isFinite(result.transfers.business.mapAfterReceiveMs) ||
    !Number.isFinite(result.transfers.business.identificationAfterReceiveMs)
    ? 'unverified' : 'measured'
  await writeFile(values.output, `${JSON.stringify(result, null, 2)}\n`, { flag: 'wx' })
  if (result.status === 'unverified') process.exitCode = 1
}
