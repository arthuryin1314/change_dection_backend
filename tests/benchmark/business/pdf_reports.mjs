import assert from 'node:assert/strict'

export const reportEndpoint = '/api/exports/pdf'
export const reportVersionsEndpoint = reportEndpoint + '/versions'
const reportTimeout = 125_000
const button = (page, name) => page.getByRole('button', { name, exact: true })

export function reportQuery(account, mode, unit = 'ha') {
  return mode === 'binary'
    ? { source: 'binary_change', result_id: account.binaryTaskId, unit }
    : { source: 'classification_change', result_id: String(account.historyResultId), unit }
}

export function reportControls(page) {
  const panel = page.getByRole('dialog', { name: 'PDF 报告', exact: true })
  const preview = page.getByRole('dialog', { name: 'PDF 报告预览', exact: true })
  return {
    panel, preview,
    open: button(page, '导出 PDF'),
    submit: button(panel, '导出 PDF'),
    download: button(panel, '下载 PDF'),
    close: button(panel, '关闭'),
    error: panel.getByRole('alert'),
    showPreview: button(panel, '预览 PDF'),
    waiting: panel.getByRole('status').filter({ hasText: 'PDF 正在导出' }),
  }
}

export function reportResponse(page, method, query) {
  return page.waitForResponse(response => {
    const request = response.request()
    const url = new URL(request.url())
    if (request.method() !== method) return false
    if (url.pathname !== reportEndpoint && !(method === 'GET' && url.pathname === reportVersionsEndpoint)) return false
    const params = method === 'POST' ? request.postDataJSON() : Object.fromEntries(url.searchParams)
    return Object.entries(query).every(([field, value]) => params?.[field] === value)
  }, { timeout: reportTimeout })
}

export async function acceptedReport(receipt, query) {
  const response = await receipt
  assert.equal(response.status(), 202)
  const { data } = await response.json()
  assert.equal(data.created, true)
  for (const [field, value] of Object.entries(query)) assert.equal(data[field], value)
  assert.ok(Number.isSafeInteger(data.id) && data.id > 0)
  return data
}

export async function existingReport(receipt, reportId) {
  const response = await receipt
  assert.equal(response.status(), 200)
  const { data } = await response.json()
  const current = Array.isArray(data) ? data[0] ?? null : data
  if (reportId !== undefined) assert.equal(current?.id, reportId)
  return current
}

export async function selectReportUnit(page, panel, label) {
  await panel.locator('.report-unit .el-select').click()
  await page.locator('.el-select-dropdown__item:visible').getByText(label, { exact: true }).click()
}

export async function previewReport(controls) {
  await controls.download.or(controls.error).first().waitFor({ timeout: reportTimeout })
  if (await controls.error.isVisible()) throw new Error(await controls.error.innerText())
  await controls.showPreview.click()
  await controls.preview.locator('iframe[title="PDF 报告预览"][src^="blob:"]')
    .or(controls.error).first().waitFor({ timeout: reportTimeout })
  if (await controls.error.isVisible()) throw new Error(await controls.error.innerText())
}

export async function closeReportPreview(controls) {
  await controls.preview.locator('.el-dialog__headerbtn').click()
  await controls.preview.waitFor({ state: 'hidden' })
}
