import { performance } from 'node:perf_hooks'

import { paintedClassification, paintedEpoch, measuredClick } from './page_timing.mjs'
import { chooseChangeInputs, fillLogin, loginCatalogReady, selectChangeInputs } from './pages.mjs'

const submitPath = '/api/change-results'
const uuid = '[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}'
const statusPath = new RegExp(`^${submitPath}/${uuid}$`, 'i')
const button = (page, name) => page.getByRole('button', { name, exact: true })
export const now = () => performance.timeOrigin + performance.now()

class BusinessFailure extends Error {
  constructor(reason, stage, status = null) {
    super(reason)
    this.evidence = { reason, stage, status }
  }
}

function responseFor(page, origin, method, matches, timeout) {
  return new Promise((resolve, reject) => {
    function isTarget(request) {
      const url = new URL(request.url())
      return url.origin === origin && request.method() === method && matches(url.pathname)
    }
    function cleanup() {
      clearTimeout(timer)
      page.off('response', onResponse)
      page.off('requestfailed', onFailure)
      page.off('close', onClose)
    }
    function onResponse(response) {
      if (!isTarget(response.request())) return
      cleanup()
      if (response.ok()) resolve(response)
      else reject(new BusinessFailure('request_failed', method, response.status()))
    }
    function onFailure(request) {
      if (!isTarget(request)) return
      cleanup()
      reject(new BusinessFailure('request_failed', method))
    }
    function onClose() {
      cleanup()
      reject(new BusinessFailure('missing_capture', 'page_closed'))
    }
    const timer = setTimeout(() => {
      cleanup()
      reject(new BusinessFailure('timeout', method))
    }, timeout)
    page.on('response', onResponse)
    page.on('requestfailed', onFailure)
    page.on('close', onClose)
  })
}

async function loginReceipt(response, account, milestones) {
  const { data } = await response.json()
  const { startTime, requestStart, responseEnd } = response.request().timing()
  if (startTime > 0 && requestStart >= 0) milestones.requestSentEpochMs = startTime + requestStart
  if (startTime > 0 && responseEnd >= 0) milestones.sessionReceivedEpochMs = startTime + responseEnd
  if (data?.userInfo?.id !== account.id || typeof data.token !== 'string' || !data.token) {
    throw new BusinessFailure('wrong_identity', 'login_receipt')
  }
}

async function catalogReceipt(response, account, milestones) {
  const { data } = await response.json()
  const { startTime, responseEnd } = response.request().timing()
  if (startTime > 0 && responseEnd >= 0) milestones.catalogReceivedEpochMs = startTime + responseEnd
  const ids = data?.items?.map(image => image.id)
  if (data?.total !== 2 || ids?.length !== 2 || !ids.includes(account.beforeImageId) || !ids.includes(account.afterImageId)) {
    throw new BusinessFailure('wrong_identity', 'catalog_receipt')
  }
}

export async function prepareBusiness({ page, origin, account, otherAccount, scenario, paced }, sample) {
  const loginButton = button(page, '登录')
  await page.goto(`${origin}/login`, { waitUntil: 'domcontentloaded' })
  await loginButton.click({ trial: true })
  const openedEpochMs = await page.evaluate(() => performance.timeOrigin)
  sample.loginPage = { openedEpochMs, readyEpochMs: await paintedEpoch(page) }
  await fillLogin(page, account)
  if (scenario === 'login') {
    const milestones = { requestSentEpochMs: null, sessionReceivedEpochMs: null,
      catalogReceivedEpochMs: null, catalogVisibleEpochMs: null, loginRequests: 0, documentRequests: 0 }
    sample.loginMilestones = milestones
    sample.required = [['POST', '/api/users/login'], ['GET', '/api/images']]
    const settings = { matches: () => true,
      primary: path => path === '/api/users/login', expectedIdentity: account.id }
    return { locator: loginButton, settings, endpoint: async timeout => {
      page.on('request', request => {
        if (request.isNavigationRequest() && request.frame() === page.mainFrame()) milestones.documentRequests++
        if (request.method() !== 'POST') return
        const target = new URL(request.url())
        if (target.origin === origin && settings.primary(target.pathname)) milestones.loginRequests++
      })
      const receipt = responseFor(page, origin, 'POST', settings.primary, timeout)
        .then(response => loginReceipt(response, account, milestones))
      const catalog = responseFor(page, origin, 'GET', path => path === '/api/images', timeout)
        .then(response => catalogReceipt(response, account, milestones))
      const [readyEpochMs] = await Promise.all([loginCatalogReady(page, origin, account, otherAccount, milestones), receipt, catalog])
      return { readyEpochMs, readySignal: 'own_catalog_row_search_and_upload_actionable' }
    } }
  }

  // Each benchmark session really signs in, and finishes authentication before the measured start.
  sample.preparationStep = 'authenticate'
  await loginButton.click()
  await loginCatalogReady(page, origin, account, otherAccount)

  if (scenario === 'history') {
    sample.preparationStep = 'open_history'
    await page.goto(`${origin}/changeDetection/change-history?mode=classification`)
    const detail = `/api/change-results/history/${account.historyResultId}`
    const render = `/api/identification-results/${account.classificationResultId}/render`
    sample.required = [['GET', detail], ['GET', render]]
    const settings = { matches: path => path === render || path === detail || path.startsWith(`${detail}/`),
      primary: path => path === render }
    return { locator: page.locator('.result-card').filter({ hasText: account.historyTitle }), settings,
      async endpoint(timeout) {
        const receipt = responseFor(page, origin, 'GET', path => path === detail, timeout)
        const renderReceipt = responseFor(page, origin, 'GET', path => path === render, timeout)
        const draw = (async () => {
          await page.locator('.visualization-body').waitFor()
          const tab = button(page, '变化前分类')
          const classificationTabClickedEpochMs = await measuredClick(tab, page)
          const map = await paintedClassification(page, render)
          return { map, classificationTabClickedEpochMs, readyEpochMs: map.readyEpochMs,
            readySignal: 'matching_classification_png_drawn_in_visible_canvas' }
        })()
        const [response, evidence] = await Promise.all([receipt, draw, renderReceipt])
        const { data } = await response.json()
        if (data?.result_id !== account.historyResultId) throw new BusinessFailure('wrong_identity', 'history_detail')
        return evidence
      } }
  }

  if (paced) {
    const menu = page.locator('.layout-menu')
    sample.preparationStep = 'open_change_menu'
    await menu.getByText('遥感影像分析模块', { exact: true }).click()
    await menu.getByText('变化检测', { exact: true }).click()
    sample.preparationStep = 'open_classification'
    await menu.getByText('地物分类对比', { exact: true }).click()
    await page.waitForURL(`${origin}/changeDetection/change`)
    sample.preparationStep = 'select_inputs'
    await chooseChangeInputs(page, account)
  } else {
    await selectChangeInputs(page, origin, account)
  }
  sample.required = [['POST', submitPath]]
  const settings = { matches: path => path === submitPath || path.startsWith(`${submitPath}/`),
    primary: (path, method) => path === submitPath && method === 'POST' }
  return { locator: button(page, '开始检测'), settings, async endpoint(timeout) {
    // Observe only the two necessary business confirmations in either arm, with no full request log in off.
    const receipt = responseFor(page, origin, 'POST', path => path === submitPath, timeout)
    const query = responseFor(page, origin, 'GET', path => statusPath.test(path), timeout)
    const [response, status] = await Promise.all([receipt, query])
    if (response.status() !== 202) throw new BusinessFailure('request_failed', 'new_receipt', response.status())
    const submitted = response.request().postDataJSON()
    const { data: accepted } = await response.json()
    const { data: confirmed } = await status.json()
    sample.businessRequestId = submitted.request_id
    const path = `${submitPath}/${submitted.request_id}`
    sample.required.push(['GET', path])
    if (submitted.before_image_id !== account.beforeImageId || submitted.after_image_id !== account.afterImageId ||
        submitted.model_id !== account.modelId || accepted?.request_id !== submitted.request_id ||
        confirmed?.request_id !== submitted.request_id || confirmed?.result_id !== accepted?.result_id ||
        new URL(status.url()).pathname !== path) throw new BusinessFailure('wrong_identity', 'change_result')
    await page.waitForFunction(() => {
      const live = document.querySelector('.analysis-progress .analysis-message[role=status]')
      return live !== null && !/正在提交|正在确认|暂时无法|失败|未完成/.test(live.textContent)
    })
    return { readyEpochMs: await paintedEpoch(page), readySignal: 'durable_matching_receipt_query_and_visible_progress' }
  } }
}

export function browserIssue(error, stage) {
  return error.evidence ?? { reason: error.name === 'TimeoutError' ? 'timeout' : 'missing_capture', stage, errorType: error.name }
}
