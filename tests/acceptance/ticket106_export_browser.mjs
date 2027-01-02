// Run against the isolated #106 fixture and the built Vue application.
import assert from 'node:assert/strict'
import { createHash, randomUUID } from 'node:crypto'
import { mkdirSync, readFileSync, writeFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { pathToFileURL } from 'node:url'
import { setTimeout as delay } from 'node:timers/promises'
import { preview } from '../../../change_detection/node_modules/vite/dist/node/index.js'
import { acceptedReport, closeReportPreview, previewReport, reportControls, reportEndpoint,
  reportResponse } from '../benchmark/business/pdf_reports.mjs'

const [directory, playwright, dist] = process.argv.slice(2)
assert.ok(directory && playwright && dist)
const fixture = JSON.parse(readFileSync(resolve(directory, 'fixture.json'), 'utf8'))
const { apiOrigin, runId } = fixture
assert.equal(runId, JSON.parse(readFileSync(resolve(directory, 'state.json'), 'utf8')).runId)
assert.equal(new URL(apiOrigin).hostname, '127.0.0.1')
const [owner, outsider] = fixture.accounts
const out = resolve(directory, 'browser')
mkdirSync(out, { recursive: true })
const { chromium } = await import(pathToFileURL(resolve(playwright)).href)
const server = await preview({
  root: resolve('../change_detection'), configFile: false, build: { outDir: resolve(dist) },
  preview: { host: '127.0.0.1', port: 0, open: false, proxy: { '/api': apiOrigin } }, logLevel: 'error',
})
const origin = 'http://127.0.0.1:' + server.httpServer.address().port
const evidence = { runId, browser: '', vectors: [], pdf: [], pages: {}, boundaries: {}, errors: [] }
const vectorPath = '/api/exports/vector'
const digest = bytes => createHash('sha256').update(bytes).digest('hex')
const button = (owner, name) => owner.getByRole('button', { name, exact: typeof name === 'string' })
const write = (name, bytes) => writeFileSync(resolve(out, name), bytes)
const json = (name, value) => write(name + '.json', JSON.stringify(value, null, 2) + '\n')
const trace = () => json('browser', evidence)
let browser
let page
let authorization

async function login(account) {
  const context = await browser.newContext({ viewport: { width: 1460, height: 1040 }, acceptDownloads: true })
  const tab = await context.newPage()
  tab.setDefaultTimeout(18000)
  tab.on('pageerror', error => evidence.errors.push(error.message))
  tab.on('request', request => {
    if (account === owner && new URL(request.url()).origin === origin && request.headers().authorization) {
      authorization = request.headers().authorization
    }
  })
  await tab.goto(origin + '/login')
  await tab.locator('input:visible').nth(0).fill(account.phone)
  await tab.locator('input:visible').nth(1).fill(account.password)
  await button(tab, '登录').click()
  await tab.waitForURL('**/database')
  await button(tab, '上传影像').waitFor()
  return tab
}

async function api(path, data) {
  assert.ok(authorization, 'The browser must first authenticate as the owner')
  const headers = { authorization }
  return data === undefined ? page.request.get(origin + path, { headers })
    : page.request.post(origin + path, { data, headers })
}

async function responseData(response, status = 200) {
  const result = await response
  assert.equal(result.status(), status, await result.text())
  return (await result.json()).data
}

async function artifact(path, filename) {
  const response = await api(path)
  assert.equal(response.status(), 200, path)
  write(filename, await response.body())
}

function history(source, id) {
  if (source === 'identification') return '/changeDetection/identification-history?resultId=' + id
  const mode = source === 'binary_change' ? 'binary' : 'classification'
  const suffix = mode === 'binary' ? 'binary:' + id : id
  return `/changeDetection/change-history?mode=${mode}&resultId=${suffix}`
}

async function visit(path) {
  await page.goto(origin + path, { waitUntil: 'domcontentloaded' })
}

async function areaInM2() {
  const control = page.locator('.area-unit-control .el-select').first()
  if ((await control.innerText()).includes('平方米')) return
  await control.click()
  await page.locator('.el-select-dropdown__item:visible').getByText('平方米', { exact: true }).click()
}

async function save(download, filename) {
  assert.ok(download.suggestedFilename().endsWith('.' + filename.split('.').at(-1)), download.suggestedFilename())
  await download.saveAs(resolve(out, filename))
  assert.equal(await download.failure(), null)
  const bytes = readFileSync(resolve(out, filename))
  return { file: filename, bytes: bytes.length, sha256: digest(bytes) }
}

async function dismissReminders() {
  const close = page.locator('.reminder-card:visible .reminder-close')
  for (const reminder of await close.all()) {
    if (await reminder.isVisible()) await reminder.click()
  }
}

async function vector(source, id, format, label) {
  const panel = page.locator('.vector-export:visible').first()
  await panel.getByLabel('矢量格式').selectOption(format)
  const receipt = page.waitForResponse(response => response.request().method() === 'POST'
    && new URL(response.url()).pathname === vectorPath)
  const download = page.waitForEvent('download', { timeout: 55000 })
  void receipt.catch(() => {})
  void download.catch(() => {})
  await dismissReminders()
  await button(panel, '导出矢量').click()
  const item = await responseData(receipt, 202)
  assert.equal(item.status, 'queued')
  assert.equal(item.source, source)
  assert.equal(String(item.result_id), String(id))
  assert.equal(item.format, format)
  const saved = await save(await download, `${label}.${format === 'gpkg' ? 'gpkg' : 'zip'}`)
  const ready = await responseData(api(`/api/exports/${item.id}`))
  assert.equal(ready.status, 'ready')
  assert.equal(ready.size_bytes, saved.bytes)
  assert.ok(Math.abs(Date.parse(ready.expires_at) - Date.now() - 24 * 3600 * 1000) < 60000)
  const repeat = page.waitForEvent('download')
  void repeat.catch(() => {})
  await dismissReminders()
  await button(panel, /下载矢量|重新下载/).click()
  assert.equal(digest(readFileSync(await (await repeat).path())), saved.sha256)
  const unchanged = await responseData(api(`/api/exports/${item.id}`))
  assert.equal(unchanged.expires_at, ready.expires_at)
  evidence.vectors.push({ source, label, format, resultId: id, id: item.id,
    accepted: 202, ready: ready.status, expires: ready.expires_at, digestStable: true, ...saved })
  trace()
}

async function pdf(source, id, label) {
  const controls = reportControls(page)
  const query = { source, result_id: String(id), unit: 'm2' }
  const receipt = reportResponse(page, 'POST', query)
  void receipt.catch(() => {})
  await dismissReminders()
  await controls.open.first().click()
  const report = await acceptedReport(receipt, query)
  await previewReport(controls)
  await closeReportPreview(controls)
  const download = page.waitForEvent('download')
  void download.catch(() => {})
  await controls.download.click()
  const saved = await save(await download, label + '.pdf')
  const previewed = await api(`${reportEndpoint}/${report.id}/preview`)
  assert.equal(previewed.status(), 200)
  assert.equal(digest(await previewed.body()), saved.sha256)
  evidence.pdf.push({ source, label, resultId: id, id: report.id, unit: 'm2', matchedPreview: true, ...saved })
  await controls.close.click()
  await controls.panel.waitFor({ state: 'hidden' })
  trace()
}

async function classification(id, label, zero = false) {
  const source = 'classification_change'
  await visit(history(source, id))
  await page.locator('.matrix-scroll table').waitFor()
  await areaInM2()
  const detailPath = `/api/change-results/history/${id}`
  const data = await responseData(api(detailPath))
  const matrix = page.locator('.matrix-scroll table')
  const capture = () => matrix.locator('tr').evaluateAll(rows => rows.map(row =>
    [...row.cells].map(cell => cell.innerText.replace(/\s+/g, ' ').trim())))
  const tableM2 = await capture()
  assert.equal(tableM2.length, 7)
  assert.ok(tableM2.slice(1).every(row => row.length === 7 && row.slice(1).every(cell => cell.endsWith('平方米'))))
  await page.locator('.area-unit-control .el-select').first().click()
  await page.locator('.el-select-dropdown__item:visible').getByText('公顷', { exact: true }).click()
  const tableHa = await capture()
  await areaInM2()
  const legend = page.locator('.transition-sidebar .legend-list')
  if (zero) {
    await page.getByText('检测完成，未发现变化（0 个图斑）', { exact: true }).waitFor()
    await page.getByText('没有可显示的地物类别变化。', { exact: true }).waitFor()
  } else await legend.waitFor()
  evidence.pages[label] = { tableM2, tableHa,
    axis: await page.getByText('行表示变化前，列表示变化后；统计范围为两期共同有效区域。').innerText(),
    diagonal: await matrix.locator('td.diagonal').allTextContents(),
    legend: await legend.locator('li').allInnerTexts(),
    stats: await page.locator('.transition-sidebar .stats-scroll tbody > tr').allInnerTexts(), data }
  for (const file of ['transition.tif', 'visualization.png', 'legend.json']) await artifact(`${detailPath}/artifacts/${file}`, `${label}-${file}`)
  await page.screenshot({ path: resolve(out, label + '-page.png'), fullPage: true, animations: 'disabled' })
  trace()
  await pdf(source, id, label)
  for (const format of ['gpkg', 'shp']) await vector(source, id, format, label)
}

async function binary(id, label, zero = false) {
  const source = 'binary_change'
  await visit(history(source, id))
  const preview = page.getByAltText(/二值变化图，黑色/)
  await preview.waitFor()
  await areaInM2()
  if (zero) await page.getByText('检测完成，未发现变化（0 个图斑）', { exact: true }).waitFor()
  const detailPath = `/api/binary-change-tasks/${id}/result`
  const data = await responseData(api(detailPath))
  evidence.pages[label] = { data, stats: await page.getByLabel('变化统计').locator('dd').allInnerTexts(),
    legend: await page.getByLabel('二值变化图图例').locator('li').allInnerTexts(),
    dimensions: await preview.evaluate(image => [image.naturalWidth, image.naturalHeight]) }
  await artifact(detailPath + '/preview', label + '-preview.png')
  const download = page.waitForEvent('download')
  void download.catch(() => {})
  await button(page, '下载 GeoTIFF').click()
  evidence.pages[label].raster = await save(await download, label + '.tif')
  await page.screenshot({ path: resolve(out, label + '-page.png'), fullPage: true, animations: 'disabled' })
  trace()
  await pdf(source, id, label)
  for (const format of ['gpkg', 'shp']) await vector(source, id, format, label)
}

async function identification(id) {
  const source = 'identification'
  await visit(history(source, id))
  const legend = page.locator('.legend-panel')
  await legend.getByText('其他（透明背景）', { exact: true }).waitFor()
  const labels = await legend.locator('.legend-label').allInnerTexts()
  assert.deepEqual(labels, ['房屋建筑', '水系', '种植土地', '林地', '道路', '其他（透明背景）'])
  const colors = await legend.locator('.legend-color').evaluateAll(elements => elements.map(element =>
    getComputedStyle(element).backgroundColor))
  evidence.pages.identification = { labels, colors }
  const grid = new URLSearchParams({ bbox: '40500000,3549808,40500448,3550000', width: '64', height: '64', srs: 'EPSG:4528' })
  await artifact(`/api/identification-results/${id}/render?${grid}`, 'identification-render.png')
  await page.screenshot({ path: resolve(out, 'identification-page.png'), fullPage: true, animations: 'disabled' })
  for (const format of ['gpkg', 'shp']) await vector(source, id, format, 'identification')
}

async function waitForResult(path, expected) {
  const deadline = Date.now() + 45000
  do {
    const response = await api(path)
    const payload = await response.json()
    const { data } = payload
    assert.ok(data && (response.ok() || response.status() === 422), JSON.stringify(payload))
    if (expected(data)) return { data, httpStatus: response.status(), message: payload.message || payload.msg }
    assert.notEqual(data.status, 'FAILED', JSON.stringify(data))
    await delay(150)
  } while (Date.now() < deadline)
  throw new Error('Result wait expired: ' + path)
}

async function submit(caseName, binary) {
  const requestId = randomUUID()
  const path = binary ? '/api/binary-change-tasks' : '/api/change-results'
  const response = await api(path, { request_id: requestId, model_id: binary ? owner.binaryModelId : owner.modelId,
    before_image_id: owner.beforeImageId, after_image_id: owner[caseName + 'ImageId'] })
  const result = await response.json()
  assert.equal(response.status(), 202, JSON.stringify(result))
  return waitForResult(`${path}/${binary ? 'requests/' : ''}${requestId}`, item =>
    caseName !== 'zero' ? item.status === 'FAILED'
      : item.status === 'SUCCEEDED' && (binary || item.mapping_status === 'SUCCEEDED'))
}

async function checkUnavailable(caseName, binary, code, message) {
  const result = await submit(caseName, binary)
  const { data, httpStatus } = result
  assert.equal(data.status, 'FAILED')
  assert.equal(httpStatus, binary ? 200 : 422)
  assert.equal(binary ? data.failure.code : data.error_code, code)
  const displayed = binary ? data.failure.message : result.message
  assert.match(displayed, message)
  const source = binary ? 'binary_change' : 'classification_change'
  const id = binary ? data.task_id : data.result_id
  const artifactResponse = await api(binary ? `/api/binary-change-tasks/${id}/result`
    : `/api/change-results/history/${id}`)
  assert.equal(artifactResponse.status(), 404)
  const exportResponse = await api(vectorPath, { source, result_id: String(id), format: 'gpkg' })
  assert.equal(exportResponse.status(), 404)
  return { status: data.status, httpStatus, code, message: displayed,
    resultStatus: artifactResponse.status(), exportStatus: exportResponse.status() }
}

try {
  browser = await chromium.launch({ channel: 'chrome', headless: true, args: ['--disable-gpu'] })
  evidence.browser = await browser.version()
  page = await login(owner)
  await identification(owner.classificationResultId)
  await classification(owner.historyResultId, 'classification')
  await binary(owner.binaryTaskId, 'binary')
  const zeroClassification = await submit('zero', false)
  const zeroBinary = await submit('zero', true)
  await classification(zeroClassification.data.result_id, 'classification-zero', true)
  await binary(zeroBinary.data.task_id, 'binary-zero', true)
  evidence.boundaries.noOverlap = {
    classification: await checkUnavailable('disjoint', false, 'NO_COMMON_VALID_AREA', /没有重叠/),
    binary: await checkUnavailable('disjoint', true, 'NO_SPATIAL_OVERLAP', /没有重叠区域/),
  }
  evidence.boundaries.noCommonValidPixels = {
    classification: await checkUnavailable('invalid_overlap', false, 'NO_COMMON_VALID_AREA', /没有可共同用于统计的区域/),
    binary: await checkUnavailable('invalid_overlap', true, 'NO_COMMON_VALID_PIXELS', /有重叠，但重叠处没有共同有效像素/),
  }
  const other = await login(outsider)
  await other.goto(origin + history('identification', owner.classificationResultId))
  await other.getByText(/暂无已保存结果/).waitFor()
  assert.equal(await other.locator('.vector-export:visible').count(), 0)
  evidence.boundaries.otherAccountHistoryCannotDownload = true
  assert.deepEqual(evidence.errors, [])
  evidence.completed = true
} catch (error) {
  if (page) await page.screenshot({ path: resolve(out, 'failure.png'), fullPage: true }).catch(() => {})
  throw error
} finally {
  trace()
  await browser?.close()
  await new Promise(resolve => server.httpServer.close(resolve))
}
