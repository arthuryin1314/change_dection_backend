// Run against ticket108_browser_fixture using the built Vue application.
import assert from 'node:assert/strict'
import { randomUUID } from 'node:crypto'
import { existsSync, readFileSync, renameSync, rmSync, writeFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { resolve } from 'node:path'
import { setTimeout as delay } from 'node:timers/promises'
import { pathToFileURL } from 'node:url'
import { loadPlaywright } from '../benchmark/browser.mjs'
import { fillLogin } from '../benchmark/business/pages.mjs'

const [directory, dist = '../change_detection/dist'] = process.argv.slice(2)
assert.ok(directory, 'Supply the disposable fixture directory')
const run = resolve(directory)
const path = name => resolve(run, name)
const read = name => JSON.parse(readFileSync(path(name), 'utf8'))
const { apiOrigin, accounts: [owner, other], runId, inferenceBoundary } = read('fixture.json')
assert.equal(runId, read('state.json').runId)
assert.match(apiOrigin, /^http:\/\/127\.0\.0\.1:\d+$/)
assert.equal((await (await fetch(apiOrigin + '/api/__a1/clock')).json()).runId, runId)

const frontend = resolve('../change_detection')
const require = createRequire(resolve(frontend, 'package.json'))
const { preview } = await import(pathToFileURL(require.resolve('vite')).href)
const { chromium } = await loadPlaywright(frontend)
const server = await preview({ root: frontend, configFile: false, build: { outDir: resolve(dist) },
  preview: { host: '127.0.0.1', port: 0, proxy: { '/api': apiOrigin } }, logLevel: 'error' })
const origin = `http://127.0.0.1:${server.httpServer.address().port}`
const button = (page, name) => page.getByRole('button', { name, exact: typeof name === 'string' })
const bell = page => button(page, /^消息与任务中心，/)
const rows = page => page.locator('.notification-row')
const row = (page, title) => rows(page).filter({ hasText: title })
const reminders = page => page.getByRole('region', { name: '新消息提醒' })
const evidence = { runId, inferenceBoundary, browser: '', steps: [], errors: [] }
const save = () => writeFileSync(path('browser.json'), JSON.stringify(evidence, null, 2) + '\n')
function record(step, data) {
  evidence.steps.push({ step, ...data })
  console.log(step, JSON.stringify(data))
  save()
}

async function eventually(check, timeout = 16000) {
  const deadline = Date.now() + timeout
  do {
    const value = await check()
    if (value) return value
    await delay(70)
  } while (Date.now() < deadline)
  throw new Error('等待条件超时')
}

async function control(action, options = {}) {
  rmSync(path('response.json'), { force: true })
  writeFileSync(path('command.pending'), JSON.stringify({ action, ...options }))
  renameSync(path('command.pending'), path('command.json'))
  await eventually(() => existsSync(path('response.json')))
  const response = read('response.json')
  assert.ok(!response.error, response.error)
  return response
}

let browser
async function login(account) {
  const context = await browser.newContext({ viewport: { width: 1440, height: 1020 }, acceptDownloads: true })
  const page = await context.newPage()
  page.setDefaultTimeout(12000)
  page.on('pageerror', error => evidence.errors.push(error.message))
  const accepted = page.waitForResponse(response => new URL(response.url()).pathname === '/api/users/login')
  await page.goto(origin + '/login')
  await fillLogin(page, account)
  await button(page, '登录').click()
  const result = (await (await accepted).json()).data
  assert.equal(result.userInfo.id, account.id)
  await page.waitForURL(origin + '/database')
  await page.getByRole('cell', { name: account.ownerImageName, exact: true }).waitFor()
  const api = async (url, options = {}) => page.request.fetch(origin + url, {
    ...options, headers: { Authorization: `Bearer ${result.token}` },
  })
  return { context, page, api }
}

const routeFor = page => new URL(page.url()).pathname + new URL(page.url()).search
async function allMessages(page) {
  await page.goto(origin + '/tasks?section=messages')
  await page.locator('.inbox-actions').waitFor()
}

async function unreadCount(page, count) {
  await eventually(async () => (await bell(page).getAttribute('aria-label')) === `消息与任务中心，${count} 条未读`)
}

async function listCount(page, count) {
  await eventually(async () => await rows(page).count() === count)
}

async function openMessage(page, title, from = 'notification-entry') {
  const entry = from === 'notification-entry' ? row(page, title).locator('.notification-entry') : from
  const [response] = await Promise.all([
    page.waitForResponse(response => /\/api\/notifications\/\d+\/open$/.test(response.url())), entry.click(),
  ])
  const data = (await response.json()).data
  const dialog = page.getByRole('dialog').filter({ visible: true })
  await dialog.waitFor()
  return { dialog, data }
}

async function closeDialog(page, dialog) {
  await page.keyboard.press('Escape')
  await dialog.waitFor({ state: 'hidden' })
}

async function dismissReminders(page) {
  const closers = page.locator('.reminder-card:visible .reminder-close')
  while (await closers.count()) await closers.first().click()
}

async function multipage(primary, recordFailure) {
  const before = await control('inventory')
  const totalBefore = before.length
  const unreadBefore = before.filter(item => item.unread).length
  const outcomes = ['success', 'failed', 'partial', 'cancelled', 'stopped']
  const samples = Array.from({ length: 23 }, (_, index) => ({
    outcome: outcomes[index % outcomes.length], title: `F4 分页样例 ${String(index).padStart(2, '0')}`,
  }))
  await primary.context.close()
  await control('issue', { samples })
  writeFileSync(path('restart'), '')
  await eventually(() => existsSync(path('restarted.json')))
  await eventually(async () => {
    try { return (await (await fetch(apiOrigin + '/api/__a1/clock')).json()).runId === runId } catch { return false }
  })
  const a = await login(owner)
  const summary = reminders(a.page).getByText(/成功 5 条.*失败 5 条.*部分完成 5 条.*已取消 4 条.*已停止 4 条/)
  await summary.waitFor()
  await unreadCount(a.page, unreadBefore + samples.length)
  record('Web 重启和重登后五类离线汇总', { route: routeFor(a.page), text: await summary.textContent(),
    unread: unreadBefore + samples.length, restart: read('restarted.json'), source: 'isolated samples' })
  await button(reminders(a.page), '查看全部消息').click()
  await a.page.waitForURL('**/tasks?section=messages')
  await listCount(a.page, 20)
  const b = await login(owner)
  await unreadCount(b.page, unreadBefore + samples.length)
  assert.equal(await reminders(b.page).getByText('离线期间收到新消息').count(), 0)
  await allMessages(b.page)
  for (const { page } of [a, b]) {
    await button(page, '加载更多').click()
    await listCount(page, totalBefore + samples.length)
  }
  const older = samples[0].title
  await button(row(a.page, older), '标为已读').click()
  await b.page.bringToFront()
  await unreadCount(b.page, unreadBefore + samples.length - 1)
  try {
    await eventually(async () => !((await row(b.page, older).getAttribute('class')) ?? '').includes('unread'), 4500)
    record('另一页标读旧页行', { expectedUnread: unreadBefore + samples.length - 1,
      rows: await rows(b.page).count(), target: older, unreadMarker: false })
  } catch {
    recordFailure('另一页标读旧页行', { expectedUnread: unreadBefore + samples.length - 1,
      rows: await rows(b.page).count(), target: older, unreadMarker: true })
  }
  await button(a.page, '全部标为已读').click()
  await unreadCount(b.page, 0)
  try {
    await eventually(async () => await b.page.locator('.notification-row.unread').count() === 0, 4500)
    record('另一页全部标读', { unread: 0, rows: await rows(b.page).count(), unreadMarkers: 0 })
  } catch {
    recordFailure('另一页全部标读', { unread: 0, unreadMarkers: await b.page.locator('.notification-row.unread').count() })
  }
  await control('issue', { samples: [{ outcome: 'success', title: 'F4 清空时保持未读' }] })
  await unreadCount(a.page, 1)
  await row(b.page, 'F4 清空时保持未读').waitFor()
  await dismissReminders(a.page)
  await button(a.page, '清空已读').click()
  await button(a.page.getByRole('dialog'), '确认清空').click()
  await listCount(a.page, 1)
  await unreadCount(b.page, 1)
  try {
    await eventually(async () => await rows(b.page).count() === 1, 7000)
    record('另一页清空已读只保留未读行', { unread: 1, remaining: await rows(b.page).allTextContents() })
  } catch {
    recordFailure('另一页清空已读只保留未读行', { unread: 1, remainingRows: await rows(b.page).count() })
  }
  const history = await a.api(`/api/change-results/history/${owner.historyResultId}`)
  assert.equal(history.status(), 200)
  record('清空已读保留业务成果', { status: history.status(), result: owner.historyResultId,
    remaining: await control('inventory') })
  await crossPageReminder(a, b, recordFailure)
  await crossPageReminderOutsideInbox(a, b, recordFailure)
  await b.context.close()
  return a
}

async function crossPageReminder(a, b, recordFailure) {
  const title = 'F4 另一页标读的提醒'
  await b.context.setOffline(true)
  await a.page.bringToFront()
  await control('issue', { samples: [{ outcome: 'failed', title }] })
  const card = reminders(a.page).locator('.reminder-card').filter({ hasText: title })
  await card.waitFor()
  await b.context.setOffline(false)
  await b.page.bringToFront()
  await row(b.page, title).waitFor()
  await button(row(b.page, title), '标为已读').click()
  await a.page.bringToFront()
  await unreadCount(a.page, 1)
  try {
    await card.waitFor({ state: 'hidden', timeout: 6000 })
    record('另一页标读后撤下原提醒卡', { title, unread: 1 })
  } catch {
    recordFailure('另一页标读后撤下原提醒卡', { title, unread: 1, card: await card.innerText() })
  }
}

async function crossPageReminderOutsideInbox(a, b, recordFailure) {
  const title = 'F4 影像目录上的已清提醒'
  await b.context.setOffline(true)
  const firstPoll = a.page.waitForResponse(response => new URL(response.url()).pathname === '/api/notifications/unread')
  await a.page.goto(origin + '/database')
  await firstPoll
  await control('issue', { samples: [{ outcome: 'failed', title }] })
  const card = reminders(a.page).locator('.reminder-card').filter({ hasText: title })
  await card.waitFor()
  await b.context.setOffline(false)
  await b.page.bringToFront()
  await row(b.page, title).waitFor()
  await button(row(b.page, title), '标为已读').click()
  await unreadCount(b.page, 1)
  await dismissReminders(b.page)
  await button(b.page, '清空已读').click()
  await button(b.page.getByRole('dialog'), '确认清空').click()
  await row(b.page, title).waitFor({ state: 'hidden' })
  await a.page.bringToFront()
  await unreadCount(a.page, 1)
  assert.equal(routeFor(a.page), '/database')
  assert.equal(await rows(a.page).count(), 0)
  try {
    await card.waitFor({ state: 'hidden', timeout: 7000 })
    record('影像目录未打开消息列表时撤下另一页已清提醒', { title, unread: 1, route: routeFor(a.page) })
  } catch {
    recordFailure('影像目录未打开消息列表时撤下另一页已清提醒', {
      title, unread: 1, route: routeFor(a.page), card: await card.innerText(),
    })
  }
}

async function cancellation(primary, recordFailure) {
  const { page } = primary
  const ready = page.waitForResponse(response => response.url().endsWith('/api/notifications/unread'))
  await page.goto(origin + '/database')
  await ready
  await control('issue', { samples: [{ kind: 'vector_export', outcome: 'cancelled',
    title: 'F4 矢量导出已取消', reason: '原历史已删除。' }] })
  const card = reminders(page).locator('.reminder-card').filter({ hasText: 'F4 矢量导出已取消' })
  await card.waitFor()
  const text = await card.innerText()
  const result = { text, route: routeFor(page), source: 'isolated cancellation terminal', expected: '已取消，不显示失败' }
  if (text.includes('矢量导出失败')) recordFailure('矢量取消的跨页提醒', result)
  else record('矢量取消的跨页提醒', result)
  const { dialog, data } = await openMessage(page, '', button(card, '查看任务'))
  await dialog.getByText('对应记录已删除，无法继续查看。', { exact: true }).waitFor()
  record('点击取消消息后只显示已删除', { target: data.target, message: data.item, route: routeFor(page) })
  await closeDialog(page, dialog)
}

async function binarySavedHistory(primary, notice, recordFailure) {
  const { page } = primary
  await allMessages(page)
  const { dialog, data } = await openMessage(page, notice.title)
  assert.equal(data.target.task_id, notice.target)
  await dialog.getByRole('link', { name: '查看已保存结果', exact: true }).click()
  await page.waitForURL(`**/change-history?mode=binary&resultId=binary:${owner.binaryTaskId}`)
  await page.getByAltText(/二值变化图，黑色/).waitFor()
  const taskDialog = page.getByRole('dialog', { name: '任务详情', exact: true })
  const observed = { notice, route: routeFor(page), overlay: await taskDialog.isVisible() }
  if (observed.overlay) recordFailure('二值旧消息的已保存结果仍被任务弹窗覆盖', observed)
  else record('二值旧消息的已保存结果可直接查看', observed)
}

async function taskHistoryFromCenter(primary, notice, recordFailure) {
  const { page } = primary
  const binary = notice.type === 'binary_change'
  const label = binary ? '二值' : '分类对比'
  const result = binary ? `binary:${owner.binaryTaskId}` : owner.historyResultId
  const mode = binary ? 'binary' : 'classification'
  await page.goto(origin + '/tasks')
  const task = page.locator('.task-row').filter({ has: page.locator(`.task-icon.${notice.type}`) })
  await task.first().click()
  await page.waitForURL(`**/tasks?task=${notice.target}`)
  const detail = page.getByRole('dialog', { name: '任务详情', exact: true })
  await detail.getByRole('link', { name: binary ? '查看已保存结果' : '查看已保存的变化面积表', exact: true }).click()
  try {
    await page.waitForURL(`**/change-history?mode=${mode}&resultId=${result}`, { timeout: 5000 })
    await detail.waitFor({ state: 'hidden' })
    const saved = binary ? page.getByAltText(/二值变化图，黑色/) : page.locator('.matrix-scroll table')
    await saved.waitFor()
    record(`完整任务中心打开${label}保存结果`, { route: routeFor(page), task: notice.target })
  } catch {
    recordFailure(`完整任务中心打开${label}保存结果`, { route: routeFor(page), task: notice.target })
  }
}

async function apiData(session, url, options = {}, statuses = [200]) {
  const response = await session.api(url, options)
  const payload = await response.json()
  assert.ok(statuses.includes(response.status()), `${url}: ${JSON.stringify(payload)}`)
  return payload.data
}

async function findNotice(predicate) {
  return eventually(async () => (await control('inventory')).find(predicate), 35000)
}

async function recentMessage(page, notice) {
  const initialClaim = page.waitForResponse(response => new URL(response.url()).pathname === '/api/notifications/reminders'
    && response.request().postDataJSON().mode === 'offline')
  await allMessages(page)
  const buttonToOpen = row(page, notice.title).locator('.notification-entry').first()
  await initialClaim
  await dismissReminders(page)
  const result = await openMessage(page, '', buttonToOpen)
  assert.equal(result.data.item.id, notice.id)
  assert.equal(result.data.target.task_id ?? result.data.target.change_result_id, notice.target)
  return result
}

async function identification(current) {
  const { page } = current
  const requestId = randomUUID()
  writeFileSync(path('fail-inference'), '')
  let result
  let failedNotice
  try {
    result = await apiData(current, '/api/identification-results', { method: 'POST', data: {
      request_id: requestId, image_id: owner.identificationImageId, model_id: owner.modelId,
    } }, [202])
    failedNotice = await findNotice(item => item.type === 'identification' && item.outcome === 'failed')
  } finally {
    rmSync(path('fail-inference'), { force: true })
  }
  const retryId = randomUUID()
  await apiData(current, `/api/identification-results/${result.result_id}/retry`, { method: 'POST', data: {
    request_id: retryId, task_id: failedNotice.target, attempt_no: 1,
  } }, [200, 202])
  const success = await findNotice(item => item.type === 'identification' && item.outcome === 'success')
  assert.equal(success.target, failedNotice.target)
  const { dialog, data } = await recentMessage(page, failedNotice)
  assert.equal(data.item.reason, failedNotice.reason)
  await dialog.getByText(failedNotice.reason, { exact: true }).first().waitFor()
  await dialog.locator('.task-heading').getByText('已完成', { exact: true }).waitFor()
  await button(dialog, '回到原任务').click()
  await page.waitForURL(`**/identification?task=${failedNotice.target}`)
  record('单期识别失败旧消息保留原文并定位原任务的最新成功结果', {
    route: routeFor(page), failed: failedNotice, success, requestId, retryId,
  })
}

async function savedClassification(current, notice) {
  const { page } = current
  const id = owner.historyResultId
  const { dialog } = await recentMessage(page, notice)
  await dialog.getByRole('link', { name: '查看已保存的变化面积表' }).click()
  await page.waitForURL(`**/change-history?mode=classification&resultId=${id}`)
  await page.locator('.matrix-scroll table').waitFor()
  record('分类对比消息落到原变化面积表', { route: routeFor(page), notice })
}

async function mapping(current) {
  const { page } = current
  const id = owner.historyResultId
  await control('issue', { samples: [{ kind: 'change_mapping', outcome: 'success', title: 'F4 补图落点', target: id }] })
  const mapping = await findNotice(item => item.title === 'F4 补图落点')
  const opened = await recentMessage(page, mapping)
  await button(opened.dialog, '查看变化记录').click()
  await page.waitForURL(`**/change-history?mode=classification&resultId=${id}`)
  await page.locator('.matrix-scroll table').waitFor()
  record('补图消息落到原变化记录', { route: routeFor(page), notice: mapping, source: 'isolated message for an actual result' })
}

async function fileFromMessage(page, dialog, label) {
  const downloaded = page.waitForEvent('download')
  await button(dialog, label).click()
  const file = await downloaded
  assert.equal(await file.failure(), null)
  return { filename: file.suggestedFilename(), bytes: readFileSync(await file.path()).length }
}

async function exportsFromMessages(current) {
  const { page } = current
  const source = { source: 'classification_change', result_id: String(owner.historyResultId) }
  for (const spec of [
    { name: '普通 ZIP', type: 'change_zip', path: '/api/exports/change-zip', download: '下载 ZIP',
      launch: { result_id: source.result_id }, sourceLink: '查看来源结果' },
    { name: 'PDF', type: 'pdf_report', path: '/api/exports/pdf', download: '下载 PDF', launch: { ...source, unit: 'ha' } },
    { name: 'GeoPackage', type: 'vector_export', path: '/api/exports/vector', download: '下载矢量',
      launch: { ...source, format: 'gpkg' }, sourceLink: '查看来源结果' },
    { name: 'Shapefile', type: 'vector_export', path: '/api/exports/vector', download: '下载矢量',
      launch: { ...source, format: 'shp' }, sourceLink: '查看来源结果' },
  ]) {
    const prior = await control('inventory')
    const receipt = await apiData(current, spec.path, { method: 'POST', data: spec.launch }, [202])
    const notice = await findNotice(item => item.type === spec.type && item.outcome === 'success'
      && !prior.some(old => old.id === item.id))
    assert.equal(notice.recipient, owner.id)
    const { dialog } = await recentMessage(page, notice)
    const file = await fileFromMessage(page, dialog, spec.download)
    assert.ok(file.bytes > 0)
    if (spec.sourceLink) {
      await button(dialog, spec.sourceLink).click()
      await page.waitForURL(`**/change-history?mode=classification&resultId=${source.result_id}`)
      await page.locator('.matrix-scroll table').waitFor()
    } else await closeDialog(page, dialog)
    const currentMessages = (await control('inventory')).filter(item => !prior.some(old => old.id === item.id))
    assert.deepEqual(currentMessages.map(item => item.id), [notice.id])
    record(`${spec.name} 消息取已有文件及来源落点`, { route: routeFor(page), receipt: receipt.id, file, notice })
    if (spec.type === 'change_zip' || spec.name === 'GeoPackage') {
      const zip = spec.type === 'change_zip'
      await control('expire_export', { kind: zip ? 'zip' : 'vector', id: receipt.id })
      const expired = await recentMessage(page, notice)
      const action = button(expired.dialog, zip ? '重新打包' : '重新导出')
      await action.waitFor()
      assert.equal(await button(expired.dialog, spec.download).count(), 0)
      const label = await action.innerText()
      await closeDialog(page, expired.dialog)
      assert.deepEqual((await control('inventory')).map(item => item.id), currentMessages.concat(prior)
        .map(item => item.id).sort((left, right) => left - right))
      record(`${spec.name} 旧消息显示过期状态并等待本人操作`, { route: routeFor(page), receipt: receipt.id,
        notice: notice.id, action: label,
        source: 'controlled expiration of actual artifact' })
    }
  }
}

async function repairedBinary(current) {
  await control('damage_binary')
  const { page } = current
  const repaired = await apiData(current, `/api/binary-change-tasks/${owner.binaryTaskId}/result/repairs`, {
    method: 'POST', data: { request_id: randomUUID() },
  }, [202])
  const notice = await findNotice(item => item.type === 'binary_repair')
  assert.equal(notice.outcome, 'success')
  const { dialog } = await recentMessage(page, notice)
  await button(dialog, '查看已保存结果').click()
  await page.waitForURL(`**/change-history?mode=binary&resultId=binary:${owner.binaryTaskId}`)
  await page.getByAltText(/二值变化图，黑色/).waitFor()
  record('二值修复消息打开原保存成果', { route: routeFor(page), receipt: repaired.id, notice })
}

const failed = []
function recordFailure(step, data) {
  failed.push(step)
  record(step, { ...data, failed: true })
}

try {
  browser = await chromium.launch({ channel: 'chrome', headless: true,
    args: ['--disable-gpu', '--host-resolver-rules=MAP *.tianditu.gov.cn ~NOTFOUND'] })
  evidence.browser = browser.version()
  const primary = await login(owner)
  const secondary = await login(other)
  await unreadCount(secondary.page, 0)
  await secondary.context.close()
  const initial = await control('inventory')
  await unreadCount(primary.page, initial.length)
  record('隔离登录与初始操作消息', { owner: owner.id, other: other.id, initial })
  await button(primary.page, /^消息与任务中心，/).click()
  const drawer = primary.page.getByRole('dialog', { name: '消息与任务中心', exact: true })
  await button(drawer, /^个人消息/).click()
  await listCount(primary.page, initial.length)
  await unreadCount(primary.page, initial.length)
  record('铃铛侧栏列出两条未读', { route: routeFor(primary.page), rows: await rows(primary.page).allTextContents() })
  await closeDialog(primary.page, drawer)
  await savedClassification(primary, initial.find(item => item.type === 'classification_change'))
  await binarySavedHistory(primary, initial.find(item => item.type === 'binary_change'), recordFailure)
  await taskHistoryFromCenter(primary, initial.find(item => item.type === 'binary_change'), recordFailure)
  await taskHistoryFromCenter(primary, initial.find(item => item.type === 'classification_change'), recordFailure)
  const a = await multipage(primary, recordFailure)
  await cancellation(a, recordFailure)
  await identification(a)
  await mapping(a)
  await exportsFromMessages(a)
  await repairedBinary(a)
  await a.context.close()
  assert.deepEqual(evidence.errors, [], '浏览器运行异常')
  assert.deepEqual(failed, [], '浏览器验收失败项')
} finally {
  save()
  await browser?.close()
  await new Promise(resolve => server.httpServer.close(resolve))
}
