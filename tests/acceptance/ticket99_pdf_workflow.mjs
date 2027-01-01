// Run from the backend repository with its isolated fixture running and a built frontend.
// node tests/acceptance/ticket99_pdf_workflow.mjs .tmp/pdf99-example <playwright/index.mjs> [dist]
import assert from 'node:assert/strict'
import { createHash } from 'node:crypto'
import { existsSync, mkdirSync, readFileSync, renameSync, rmSync, writeFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { pathToFileURL } from 'node:url'
import { preview } from '../../../change_detection/node_modules/vite/dist/node/index.js'
import { acceptedReport, closeReportPreview, existingReport, previewReport, reportControls, reportEndpoint,
  reportQuery, reportResponse, reportVersionsEndpoint, selectReportUnit } from '../benchmark/business/pdf_reports.mjs'

const [directory, playwright, dist = '../change_detection/dist', mode = 'all'] = process.argv.slice(2)
assert.ok(directory && playwright, 'Supply the fixture directory and Playwright entry point.')
const run = resolve(directory)
const read = name => JSON.parse(readFileSync(resolve(run, name + '.json'), 'utf8'))
const { apiOrigin, accounts, runId } = read('fixture')
assert.equal(runId, read('state').runId)
assert.equal(new URL(apiOrigin).hostname, '127.0.0.1')
const out = resolve(run, 'browser')
const trace = resolve(out, 'workflow.json')
mkdirSync(out, { recursive: true })
const { chromium } = await import(pathToFileURL(resolve(playwright)).href)
const server = await preview({
  root: resolve('../change_detection'), configFile: false, build: { outDir: resolve(dist) },
  preview: { host: '127.0.0.1', port: 0, open: false, proxy: { '/api': apiOrigin } }, logLevel: 'error',
})
const origin = 'http://127.0.0.1:' + server.httpServer.address().port
const [owner, outsider] = accounts
const tokens = new WeakMap()
const posts = []
const errors = []
const evidence = { runId, scenarios: [], errors }
const button = (page, name) => page.getByRole('button', { name, exact: typeof name === 'string' })
const pause = ms => new Promise(resolve => setTimeout(resolve, ms))
const digest = bytes => createHash('sha256').update(bytes).digest('hex')
const visit = (page, path) => page.goto(origin + path, { waitUntil: 'domcontentloaded' })
const pdf = reportEndpoint
let browser
let activePage

function record(step, data = true) {
  evidence.scenarios.push({ step, data })
  writeFileSync(trace, JSON.stringify(evidence, null, 2) + '\n')
  console.log(step, JSON.stringify(data))
}

async function screenshot(panel, name) {
  await panel.screenshot({ path: resolve(out, name + '.png'), animations: 'disabled' })
}

async function control(action, data = {}) {
  const command = resolve(run, 'command.json')
  const response = resolve(run, 'response.json')
  rmSync(response, { force: true })
  writeFileSync(command + '.pending', JSON.stringify({ action, ...data }))
  renameSync(command + '.pending', command)
  for (let i = 0; i < 200; i++) {
    if (existsSync(response)) {
      const result = read('response')
      assert.ok(!result.error, result.error)
      return result
    }
    await pause(50)
  }
  throw new Error('Fixture command did not finish: ' + action)
}

async function login(account) {
  const context = await browser.newContext({ viewport: { width: 1440, height: 1000 }, acceptDownloads: true })
  context.setDefaultTimeout(8000)
  context.on('page', page => {
    page.on('pageerror', error => errors.push(error.message))
    page.on('request', request => {
      const url = new URL(request.url())
      if (url.origin !== origin) return
      const authorization = request.headers().authorization
      if (authorization) tokens.set(context, authorization)
      if (url.pathname === pdf && request.method() === 'POST') posts.push(request.postDataJSON())
    })
  })
  const page = await context.newPage()
  await visit(page, '/login')
  await page.locator('input:visible').nth(0).fill(account.phone)
  await page.locator('input:visible').nth(1).fill(account.password)
  await button(page, '登录').click()
  await page.waitForURL('**/database')
  await button(page, '上传影像').waitFor()
  return page
}

function queryFor(mode, unit) {
  return reportQuery(owner, mode, unit)
}

async function history(page, mode, unit = 'ha') {
  activePage = page
  const prefix = mode === 'binary' ? 'binary:' : ''
  await visit(page, `/changeDetection/change-history?mode=${mode}&resultId=${prefix}${queryFor(mode).result_id}`)
  const controls = reportControls(page)
  await controls.open.first().click()
  await controls.panel.waitFor()
  if (unit !== 'ha') {
    await selectReportUnit(page, controls.panel, { m2: '平方米', km2: '平方公里' }[unit])
  }
  return controls
}

async function historyLookup(page, mode, id) {
  const query = queryFor(mode)
  const receipt = reportResponse(page, 'GET', query)
  void receipt.catch(() => {})
  const controls = await history(page, mode)
  assert.equal(new URL((await receipt).url()).pathname, reportVersionsEndpoint)
  await existingReport(receipt, id)
  return controls
}

async function api(page, url, data) {
  const authorization = tokens.get(page.context())
  assert.ok(authorization, 'A real login is required for API evidence')
  const headers = { authorization }
  return data === undefined ? page.request.get(origin + url, { headers })
    : page.request.post(origin + url, { headers, data })
}

async function post(page, mode, unit, name) {
  const controls = reportControls(page)
  const [response] = await Promise.all([
    reportResponse(page, 'POST', queryFor(mode, unit)),
    button(controls.panel, name).click(),
  ])
  return response
}

async function submit(page, mode, unit, name = '导出 PDF') {
  const response = await post(page, mode, unit, name)
  const payload = await response.json()
  assert.equal(response.status(), 202, JSON.stringify(payload))
  assert.equal(payload.data.created, true)
  return payload.data
}

async function download(page, id, filename, controls = reportControls(page)) {
  await previewReport(controls)
  await closeReportPreview(controls)
  const [saved] = await Promise.all([page.waitForEvent('download'), controls.download.click()])
  const bytes = readFileSync(await saved.path())
  assert.equal(bytes.subarray(0, 5).toString(), '%PDF-')
  const response = await api(page, `${pdf}/${id}/preview`)
  assert.equal(response.status(), 200)
  const sha256 = digest(bytes)
  assert.equal(sha256, digest(await response.body()))
  if (filename) writeFileSync(resolve(out, filename + '.pdf'), bytes)
  return { sha256, bytes: bytes.length }
}

async function report(page, id) {
  const response = await api(page, `${pdf}/${id}`)
  assert.equal(response.status(), 200)
  return (await response.json()).data
}

async function original(page, mode) {
  const [response] = await Promise.all([reportResponse(page, 'POST', queryFor(mode)), history(page, mode)])
  const initial = await acceptedReport(Promise.resolve(response), queryFor(mode))
  const file = await download(page, initial.id, mode + '-initial')
  const ready = await report(page, initial.id)
  assert.equal(ready.status, 'ready')
  assert.ok(Date.parse(ready.generated_at) > 0)
  record(mode + '-initial', { id: initial.id, generated: ready.generated_at, ...file })
  return { ...ready, ...file }
}

async function showUpdate(page, mode, oldName, nextName) {
  const controls = await history(page, mode)
  await checkDifference(controls, oldName, nextName)
  await button(controls.panel, '另存更新版').click()
  await button(controls.panel, '确认另存更新版').waitFor()
  return controls
}

async function checkDifference(controls, oldName, nextName) {
  await controls.panel.getByText('影像资料已修改', { exact: false }).first().waitFor()
  const dial = await controls.panel.innerText()
  assert.ok(dial.includes(oldName) && dial.includes(nextName), dial)
}

async function selectVersion(page, id) {
  const controls = reportControls(page)
  const combobox = controls.panel.getByRole('combobox', { name: '报告版本' })
  await combobox.press('ArrowDown')
  const item = page.getByRole('option', { name: new RegExp(`#${id}(?!\\d)`) })
  const text = await item.innerText()
  await item.click()
  return text
}

async function openRebuild(page, mode, id) {
  const controls = await history(page, mode)
  assert.match(await selectVersion(page, id), /原版|更新版/)
  await controls.panel.getByText('PDF 文件缺失或损坏。', { exact: true }).waitFor()
  assert.equal(await controls.download.count(), 0)
  await button(controls.panel, '按原资料重建').click()
  return controls
}

async function duplicate(tab, other, mode, label, operation, base) {
  const receipts = await Promise.all([post(tab, mode, 'ha', label), post(other, mode, 'ha', label)])
  const result = await Promise.all(receipts.map(response => response.json()))
  assert.deepEqual(receipts.map(response => response.status()).sort(), [200, 202], JSON.stringify(result))
  const data = result.map(entry => entry.data)
  assert.deepEqual(data.map(entry => entry.created).sort(), [false, true])
  for (const entry of data) {
    assert.equal(entry.id, data[0].id)
    assert.equal(entry.task_id, data[0].task_id)
    assert.equal(entry.operation, operation)
    assert.equal(entry.base_export_id, base)
  }
  return data[0]
}

async function reportState(page, id, status) {
  for (let attempt = 0; attempt < 120; attempt++) {
    const item = await report(page, id)
    if (item.status === status) return item
    await pause(100)
  }
  assert.fail(`Report #${id} did not reach ${status}: ${JSON.stringify(await report(page, id))}`)
}

async function openMessage(page, mode, anchor, text, label = 'PDF 报告 ·') {
  activePage = page
  await visit(page, '/tasks')
  const sourceLabel = mode === 'binary' ? '二值变化检测' : '地物分类对比'
  const message = page.locator('.notification-entry').filter({ hasText: sourceLabel })
    .filter({ hasText: label }).filter({ hasText: text }).filter({ hasText: '公顷' })
  const detail = page.waitForResponse(response => response.request().method() === 'GET'
    && new URL(response.url()).pathname === `${pdf}/${anchor}`)
  void detail.catch(() => {})
  await message.click()
  assert.equal((await detail).status(), 200)
  const dialog = page.getByRole('dialog').filter({ has: page.locator('.pdf-export') })
  await dialog.waitFor()
  return {
    panel: dialog, download: button(dialog, '下载 PDF'),
    preview: page.getByRole('dialog', { name: 'PDF 报告预览', exact: true }),
    showPreview: button(dialog, '预览 PDF'), error: dialog.getByRole('alert'),
  }
}

async function foreignCheck(page, mode, item) {
  const query = new URLSearchParams(queryFor(mode))
  const checks = await Promise.all([
    api(page, `${reportVersionsEndpoint}?${query}`), api(page, `${pdf}/${item.id}`),
    api(page, `${pdf}/${item.id}/preview`), api(page, `${pdf}/${item.id}/download`, {}),
    api(page, `/api/tasks/${item.task_id}`),
  ])
  assert.deepEqual(checks.map(result => result.status()), [404, 404, 404, 404, 404])
  return checks.map(result => result.status())
}

async function staleConfirmation(page, mode, initialName, updateName, updateDate) {
  const controls = await showUpdate(page, mode, initialName, updateName)
  const before = await control('stats')
  await control('metadata', { name: mode + '-确认期间再改' })
  const response = await post(page, mode, 'ha', '确认另存更新版')
  assert.equal(response.status(), 409)
  assert.equal((await response.json()).data.error_code, 'REPORT_MATERIALS_CHANGED')
  await controls.error.waitFor()
  assert.match(await controls.error.innerText(), /再次变化/)
  assert.deepEqual(await control('stats'), before)
  await control('metadata', { name: updateName, date: updateDate })
  await button(controls.panel, '重新查询').click()
  await checkDifference(controls, initialName, updateName)
  record('classification-stale-confirmation', { rejected: true, retryShows: updateName })
}

async function workflow(page, other, stranger, mode) {
  const initialName = owner.beforeImageName
  const initialDate = '2024-03-01'
  const updateName = mode + '-确认更新'
  const updateDate = '2024-06-03'
  const failureName = mode + '-故障后重试'
  const failureDate = '2024-07-04'
  await control('metadata', { name: initialName, date: initialDate })
  const initial = await original(page, mode)
  await control('metadata', { region: '不在报告展示的区域' })
  await historyLookup(page, mode, initial.id)
  assert.deepEqual((await report(page, initial.id)).material_changes, [])

  const beforeSwitch = posts.length
  const otherUnit = reportResponse(page, 'GET', queryFor(mode, 'm2'))
  void otherUnit.catch(() => {})
  await selectReportUnit(page, reportControls(page).panel, '平方米')
  assert.equal(await existingReport(otherUnit), null)
  assert.equal(posts.length, beforeSwitch)
  const m2 = await submit(page, mode, 'm2')
  const m2File = await download(page, m2.id, mode + '-square-metres')
  const beforeCancel = await control('stats')

  await control('metadata', { name: updateName, date: updateDate })
  const beforeCancelPosts = posts.length
  const firstPage = await showUpdate(page, mode, initialName, updateName)
  assert.match(await firstPage.panel.innerText(), /2024-03-01 → 2024-06-03/)
  assert.equal(await firstPage.panel.locator(`time[datetime="${initial.generated_at}"]`).count(), 1)
  await screenshot(firstPage.panel, mode + '-confirm-update')
  await button(firstPage.panel, '取消').click()
  assert.equal(await button(firstPage.panel, '确认另存更新版').count(), 0)
  assert.equal((await download(page, initial.id)).sha256, initial.sha256)
  const afterCancel = await control('stats')
  assert.equal(posts.length, beforeCancelPosts)
  assert.deepEqual(afterCancel.reports, beforeCancel.reports)
  assert.deepEqual(afterCancel.notifications, beforeCancel.notifications)
  record(mode + '-no-write', { hiddenField: 'region_name', unitLookup: 'm2', cancelled: true })

  if (mode === 'classification') await staleConfirmation(page, mode, initialName, updateName, updateDate)
  await showUpdate(page, mode, initialName, updateName)
  await showUpdate(other, mode, initialName, updateName)
  await control('pause')
  let update
  try {
    update = await duplicate(page, other, mode, '确认另存更新版', 'update', initial.id)
    const count = posts.length
    const reopened = await historyLookup(other, mode, update.id)
    await reopened.waiting.waitFor()
    assert.equal(posts.length, count)
  } finally {
    await control('resume')
  }
  const updateFile = await download(page, update.id, mode + '-update')
  const updated = await report(page, update.id)
  assert.equal(updated.operation, 'update')
  assert.ok(Date.parse(updated.generated_at) > Date.parse(initial.generated_at))
  assert.match(await selectVersion(page, initial.id), /原版/)
  assert.equal((await download(page, initial.id)).sha256, initial.sha256)
  const beforeMessage = posts.length
  const startingMessage = await openMessage(other, mode, initial.id, initialName)
  assert.equal((await download(other, initial.id, undefined, startingMessage)).sha256, initial.sha256)
  assert.equal(posts.length, beforeMessage)
  const foreign = await foreignCheck(stranger, mode, update)
  record(mode + '-updated', { id: update.id, base: initial.id, requests: 2, messageDownloaded: initial.id,
    foreign, generated: updated.generated_at, ...updateFile })

  await control('metadata', { name: failureName, date: failureDate })
  await showUpdate(page, mode, updateName, failureName)
  await control('pause')
  let failure
  const inputFile = mode === 'binary' ? 'binary' : 'original'
  let damaged = false
  try {
    failure = await submit(page, mode, 'ha', '确认另存更新版')
    await reportState(page, failure.id, 'running')
    await control('damage', { file: inputFile })
    damaged = true
    await control('resume')
    await button(reportControls(page).panel, '重试导出 PDF').waitFor()
    assert.equal((await report(page, failure.id)).status, 'failed')
    assert.match(await selectVersion(page, initial.id), /原版/)
    assert.equal((await download(page, initial.id)).sha256, initial.sha256)
    await selectReportUnit(page, reportControls(page).panel, '平方米')
    assert.equal((await download(page, m2.id)).sha256, m2File.sha256)
  } finally {
    if (damaged) await control('restore', { file: inputFile })
    await control('resume')
  }
  await history(page, mode)
  const retry = await submit(page, mode, 'ha', '重试导出 PDF')
  const retryFile = await download(page, retry.id, mode + '-retry')
  assert.equal(retry.base_export_id, failure.id)
  assert.equal(retry.operation, 'retry')
  record(mode + '-failed-and-retried', { failed: failure.id, kept: [initial.id, m2.id], retry: retry.id, ...retryFile })

  await control('corrupt', { file: 'pdf', id: initial.id })
  assert.equal((await api(page, `${pdf}/${initial.id}/preview`)).status(), 409)
  const requiredFile = mode === 'binary' ? 'binary' : 'transfer'
  await control('damage', { file: requiredFile })
  try {
    const controls = await openRebuild(page, mode, initial.id)
    const missing = await post(page, mode, 'ha', '确认按原资料重建')
    assert.equal(missing.status(), 409)
    await controls.error.waitFor()
    const error = await controls.error.innerText()
    assert.match(error, mode === 'binary' ? /二值|变化图/ : /变化转移图/)
    await screenshot(controls.panel, mode + '-rebuild-missing-source')
    assert.match(await selectVersion(page, update.id), /更新版/)
    assert.equal((await download(page, update.id)).sha256, updateFile.sha256)
    record(mode + '-missing-source', { status: missing.status(), error, available: update.id })
  } finally {
    await control('restore', { file: requiredFile })
  }
  await openRebuild(page, mode, initial.id)
  await openRebuild(other, mode, initial.id)
  await control('pause')
  let rebuild
  try {
    rebuild = await duplicate(page, other, mode, '确认按原资料重建', 'rebuild', initial.id)
  } finally {
    await control('resume')
  }
  const rebuildFile = await download(page, rebuild.id, mode + '-rebuild')
  const rebuilt = await report(page, rebuild.id)
  const reportPanel = reportControls(page).panel
  assert.match(await reportPanel.innerText(), /重建生成时间/)
  assert.equal(await reportPanel.locator(`time[datetime="${rebuilt.generated_at}"]`).count(), 1)
  assert.ok(Date.parse(rebuilt.generated_at) > Date.parse(initial.generated_at))
  assert.notEqual(rebuildFile.sha256, initial.sha256)
  assert.equal(rebuilt.snapshot_revision, initial.snapshot_revision)
  assert.notEqual(rebuilt.snapshot_revision, updated.snapshot_revision)
  await screenshot(reportPanel, mode + '-rebuilt')
  const rebuiltMessage = await openMessage(other, mode, initial.id, initialName)
  assert.equal((await download(other, rebuild.id, undefined, rebuiltMessage)).sha256, rebuildFile.sha256)
  const beforeExpire = posts.length
  await control('expire', { id: update.id })
  const expiredMessage = await openMessage(other, mode, update.id, updateName, 'PDF 报告（更新版）')
  await button(expiredMessage.panel, '重新导出 PDF').waitFor()
  assert.equal(await expiredMessage.download.count(), 0)
  assert.equal(beforeExpire, posts.length)
  record(mode + '-rebuilt', { id: rebuild.id, base: initial.id, requests: 2, generated: rebuilt.generated_at,
    originalMessageDownloaded: rebuild.id, expiredMessage: update.id, ...rebuildFile })

  evidence[mode] = {
    initial: { id: initial.id, name: initialName, date: initialDate },
    update: { id: update.id, name: updateName, date: updateDate },
    retry: { id: retry.id, name: failureName, date: failureDate },
    rebuild: { id: rebuild.id, name: initialName, date: initialDate },
  }
  return { initial, m2, update, failure, retry, rebuild }
}

async function deleteHistory(page, operationPage, mode, reports) {
  const sourceLabel = mode === 'binary' ? '二值' : '分类'
  await control('metadata', { name: mode + '-删除期间更新', date: '2024-08-05' })
  await showUpdate(operationPage, mode, owner.beforeImageName, mode + '-删除期间更新')
  await control('pause')
  try {
    const pending = await submit(operationPage, mode, 'ha', '确认另存更新版')
    await reportState(operationPage, pending.id, 'running')
    await visit(page, `/changeDetection/change-history?mode=${mode}`)
    await page.locator('.result-row input').first().check()
    await button(page, '查看可删除的记录').click()
    const confirmation = button(page, /确认删除 1 条/)
    await confirmation.waitFor()
    const dialog = page.getByRole('dialog').filter({ has: confirmation })
    const deletionText = await dialog.innerText()
    assert.match(deletionText, /将停止 1 项 PDF 导出/)
    assert.match(deletionText, /将同时删除 \d+ 份已导出的 PDF 报告/)
    await screenshot(dialog, mode + '-delete-history')
    await button(dialog, '取消').click()
    assert.equal((await report(page, pending.id)).status, 'running')
    await button(page, '查看可删除的记录').click()
    const [receipt] = await Promise.all([
      page.waitForResponse(response => response.url().endsWith('/delete-confirm')), confirmation.click(),
    ])
    assert.equal(receipt.status(), 200)
    const result = await receipt.json()
    await control('resume')
    for (const id of [...Object.values(reports).map(report => report.id), pending.id]) {
      const response = await api(page, `${pdf}/${id}/preview`)
      assert.equal(response.status(), 404, sourceLabel + ' report #' + id)
    }
    const beforeMessage = posts.length
    await visit(page, '/tasks')
    await page.locator('.notification-entry').filter({ hasText: 'PDF 报告' })
      .filter({ hasText: owner.beforeImageName }).filter({ hasText: '公顷' }).filter({ hasText: sourceLabel })
      .first().click()
    await page.getByRole('dialog').getByText(/已删除|不可查看/).first().waitFor()
    assert.equal(await page.getByRole('dialog').getByRole('button', { name: '下载 PDF', exact: true }).count(), 0)
    assert.equal(posts.length, beforeMessage)
    record(mode + '-history-deleted', { affected: Object.values(reports).map(report => report.id),
      lateReport: pending.id, result: result.data, consent: deletionText })
    return pending
  } finally {
    await control('resume')
  }
}

async function waitForHistoryCleanup() {
  const deadline = Date.now() + 73000
  while (Date.now() < deadline) {
    const state = await control('stats')
    if (state.reports.every(report => report.cleaned && !report.product && !report.snapshot)) return state
    await pause(1000)
  }
  assert.fail('PDF history files were not cleaned: ' + JSON.stringify(await control('stats')))
}

try {
  browser = await chromium.launch({ channel: 'chrome', headless: true,
    args: ['--disable-background-timer-throttling', '--disable-renderer-backgrounding'] })
  const ownerPage = await login(owner)
  if (mode === 'red') {
    await original(ownerPage, 'classification')
    await control('metadata', { name: '验收-分类更新', date: '2024-06-03' })
    await showUpdate(ownerPage, 'classification', owner.beforeImageName, '验收-分类更新')
  } else {
    const secondPage = await ownerPage.context().newPage()
    const foreignPage = await login(outsider)
    const before = await control('stats')
    const classification = await workflow(ownerPage, secondPage, foreignPage, 'classification')
    const binary = await workflow(ownerPage, secondPage, foreignPage, 'binary')
    assert.deepEqual((await control('stats')).inferenceJobs, before.inferenceJobs)
    const classificationDeletion = await deleteHistory(ownerPage, secondPage, 'classification', classification)
    const binaryDeletion = await deleteHistory(ownerPage, secondPage, 'binary', binary)
    const final = await waitForHistoryCleanup()
    assert.ok(final.inferenceJobs.every(job => before.inferenceJobs.includes(job)))
    for (const entry of [...Object.values(classification), ...Object.values(binary), classificationDeletion, binaryDeletion]) {
      assert.equal(final.notifications.filter(([task]) => task === entry.task_id).length, 1)
    }
    for (const { id } of [classificationDeletion, binaryDeletion]) {
      const item = final.reports.find(row => row.id === id)
      assert.equal(item.generated, null)
      assert.equal(item.product, false)
    }
    record('terminal-notifications-and-inference', final)
  }
  assert.deepEqual(errors, [])
  evidence.completed = true
} catch (error) {
  evidence.failure = error.message
  if (activePage) {
    evidence.lastVisibleText = (await activePage.locator('body').innerText({ timeout: 1500 }).catch(() => '')).slice(-1600)
    await activePage.screenshot({ path: resolve(out, 'failed.png'), timeout: 2000 }).catch(() => {})
  }
  throw error
} finally {
  writeFileSync(trace, JSON.stringify(evidence, null, 2) + '\n')
  await browser?.close()
  await server.close()
}
