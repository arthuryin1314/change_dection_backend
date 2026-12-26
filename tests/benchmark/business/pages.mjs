import assert from 'node:assert/strict'
import { performance } from 'node:perf_hooks'
import { paintedClassification, paintedEpoch, measuredClick } from './page_timing.mjs'

const submitPath = '/api/change-results'
const historyPage = '/changeDetection/change-history?mode=classification'
const button = (page, name) => page.getByRole('button', { name, exact: true })

export async function limit(promise, milliseconds) {
  let timer
  try {
    return await Promise.race([promise, new Promise(resolve => { timer = setTimeout(() => resolve(null), milliseconds) })])
  } finally {
    clearTimeout(timer)
  }
}

export async function login(session, otherAccount) {
  const { page, origin, account, attempt } = session
  await fillLogin(page, account)
  return attempt('login', 1, {
    matches: path => ['/api/users/login', '/api/users/info', '/api/images'].includes(path),
    primary: path => path === '/api/users/login', expectedIdentity: account.id,
    required: [['POST', '/api/users/login'], ['GET', '/api/images']],
  }, async (sample, primary) => {
    sample.clickedEpochMs = await measuredClick(button(page, '登录'), page)
    const receipt = await limit(primary, 15_000)
    assert.equal(receipt?.returnedIdentity, String(account.id), 'login returned a different isolated account')
    sample.readyEpochMs = await loginCatalogReady(page, origin, account, otherAccount)
    sample.readySignal = 'own_catalog_row_search_and_upload_actionable'
  })
}

export async function fillLogin(page, account) {
  await page.getByPlaceholder('请输入手机号', { exact: true }).fill(account.phone)
  await page.getByPlaceholder('请输入密码', { exact: true }).fill(account.password)
}

export async function loginCatalogReady(page, origin, account, otherAccount, milestones) {
  await page.waitForURL(`${origin}/database`)
  await page.getByRole('cell', { name: account.ownerImageName, exact: true }).waitFor()
  if (milestones !== undefined) {
    milestones.catalogVisibleEpochMs = await page.evaluate(() => performance.timeOrigin + performance.now())
  }
  if (otherAccount !== undefined) {
    assert.equal(await page.getByRole('cell', { name: otherAccount.ownerImageName, exact: true }).count(), 0)
  }
  await page.getByPlaceholder('搜索影像名称', { exact: true }).click({ trial: true })
  await button(page, '上传影像').click({ trial: true })
  return paintedEpoch(page)
}

export async function selectChangeInputs(page, origin, account) {
  await page.goto(`${origin}/changeDetection/change`)
  await chooseChangeInputs(page, account)
}

export async function chooseChangeInputs(page, account) {
  await page.locator('.model-control .el-select').click()
  await page.getByRole('option').filter({ hasText: account.modelLabel }).click()
  for (const [period, name] of [['变化前', account.beforeImageName], ['变化后', account.afterImageName]]) {
    const panel = page.locator('.period-panel').filter({ has: page.getByText(period, { exact: true }) })
    await panel.getByRole('cell', { name, exact: true }).click()
  }
}

export async function classificationSubmission(session) {
  const { page, origin, account, attempt } = session
  await selectChangeInputs(page, origin, account)
  await attempt('classification-submit', 1, {
    matches: path => path === submitPath || path.startsWith(`${submitPath}/`),
    primary: (path, method) => path === submitPath && method === 'POST',
    required: [['POST', submitPath]],
  }, async (sample, primary) => {
    sample.clickedEpochMs = await measuredClick(button(page, '开始检测'), page)
    const receipt = await limit(primary, 20_000)
    assert.ok(receipt?.status === 200 || receipt?.status === 202, 'submitted comparison did not receive a receipt')
    assert.equal(receipt.returnedIdentity, receipt.expectedIdentity)
    sample.businessRequestId = receipt.expectedIdentity
    await page.waitForFunction(() => {
      const status = document.querySelector('.analysis-progress .analysis-message[role=status]')
      return status !== null && !/正在提交|正在确认|暂时无法|失败|未完成/.test(status.textContent)
    })
    sample.readyEpochMs = await paintedEpoch(page)
    sample.readySignal = 'matching_receipt_and_visible_analysis_progress'
    if (receipt.status === 202) {
      sample.required.push(['GET', `${submitPath}/${receipt.expectedIdentity}`])
    }
    await page.getByText('变化分析已完成', { exact: true }).waitFor({ timeout: 90_000 })
    sample.completedVisibleEpochMs = await paintedEpoch(page)
  })
}

export async function historicalClassification(session) {
  const { page, origin, account, attempt, captureFailures } = session
  const detail = `/api/change-results/history/${account.historyResultId}`
  const render = `/api/identification-results/${account.classificationResultId}/render`
  const tab = () => button(page, '变化前分类')
  const historyRow = () => page.locator('.result-card').filter({ hasText: account.historyTitle })
  const visitHistory = () => page.goto(`${origin}${historyPage}`)
  const markMap = async sample => {
    const evidence = await paintedClassification(page, render)
    sample.readyEpochMs = evidence.readyEpochMs
    sample.map = evidence
    sample.readySignal = 'matching_classification_png_drawn_in_visible_canvas'
  }
  const openMap = async sample => {
    await page.locator('.visualization-body').waitFor()
    sample.classificationTabClickedEpochMs = await measuredClick(tab(), page)
    await markMap(sample)
  }
  const mapAttempt = { matches: path => path === render, primary: path => path === render,
    required: [['GET', render]] }

  await visitHistory()
  await attempt('history-classification', 1, {
    matches: path => path === render || path === detail || path.startsWith(`${detail}/`),
    primary: path => path === render,
    required: [['GET', detail], ['GET', render]],
  }, async sample => {
    sample.clickedEpochMs = await measuredClick(historyRow(), page)
    await openMap(sample)
  })
  if (!captureFailures) return

  await visitHistory()
  await attempt('history-timeout', 1, { ...mapAttempt, injection: 'timeout' }, async (sample, primary) => {
    sample.deadlineMs = 200
    sample.holdMs = 800
    sample.clickedEpochMs = await measuredClick(historyRow(), page)
    const deadline = sample.clickedEpochMs + sample.deadlineMs
    const remaining = Math.max(0, deadline - (performance.timeOrigin + performance.now()))
    const response = await limit(primary, remaining)
    sample.timedOut = response === null || response.finishedEpochMs > deadline
    sample.firstDecisionEpochMs = performance.timeOrigin + performance.now()
    await openMap(sample)
  })

  await visitHistory()
  await attempt('history-missing', 1, { ...mapAttempt, injection: 'missing-capture' }, async sample => {
    sample.clickedEpochMs = await measuredClick(historyRow(), page)
    await openMap(sample)
  })

  await visitHistory()
  await attempt('history-retry', 1, { ...mapAttempt, injection: 'failed-response' }, async sample => {
    sample.clickedEpochMs = await measuredClick(historyRow(), page)
    await tab().click()
    await button(page, '重试变化前分类').waitFor()
    sample.feedbackEpochMs = await paintedEpoch(page)
    sample.feedbackSignal = 'classification_retry_button_visible'
  })
  await attempt('history-retry', 2, mapAttempt, async sample => {
    sample.clickedEpochMs = await measuredClick(button(page, '重试变化前分类'), page)
    await markMap(sample)
  })

  await visitHistory()
  await attempt('history-wrong-id', 1, {
    matches: path => path === detail, primary: path => path === detail,
    required: [['GET', detail]], injection: 'wrong-identity',
    expectedIdentity: account.historyResultId, wrongIdentity: account.historyResultId + 1_000_000,
  }, async (sample, primary) => {
    sample.clickedEpochMs = await measuredClick(historyRow(), page)
    assert.ok(await limit(primary, 15_000), 'wrong-number response was not observed')
  })
}
